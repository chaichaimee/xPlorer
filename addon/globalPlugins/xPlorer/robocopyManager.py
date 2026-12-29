# robocopyManager.py

import ui
import os
import wx
import gui

import subprocess
import threading
import tempfile
import time
import re
import json
import ctypes
import addonHandler
import core
import tones
from logHandler import log
from . import freezeManager
from .folderTools import CONFIG_DIR
from .progressDialog import TransferProgressDialog, setProcessSuspended

addonHandler.initTranslation()

DRIVE_REMOVABLE = 2
PROCESS_POLL_INTERVAL_SECONDS = 0.3
# How often the (relatively expensive) destination-size walk is refreshed.
# Kept coarse on purpose: re-measuring a growing destination tree too often
# adds real I/O load on exactly the slow drives this is meant to help.
PROGRESS_MEASURE_INTERVAL_SECONDS = 1.0
# How often the progress dialog itself is allowed to repaint/re-announce.
PROGRESS_UI_MIN_INTERVAL_SECONDS = 1.0
FAILED_TRANSFERS_FILE = os.path.join(CONFIG_DIR, "failed_transfers.json")
ROBOCOPY_ERROR_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\).*$")
# "2026/12/12 10:00:00 ERROR 5 (0x00000005) Copying File C:\\a\\b.txt" followed by a reason line.
# The word before the error number is translated by Windows, so it is not matched.
ROBOCOPY_ERROR_LINE_RE = re.compile(r"\s\d+\s+\(0x[0-9A-Fa-f]{8}\)\s+(.*\S)")
# Summary rows with six integer columns: the first is Dirs, the second is Files, in every language.
ROBOCOPY_SUMMARY_ROW_RE = re.compile(
	r"^[^:\r\n]+:[ \t]*(\d+)[ \t]+(\d+)[ \t]+(\d+)[ \t]+(\d+)[ \t]+(\d+)[ \t]+(\d+)[ \t\r]*$", re.MULTILINE)
# Cap on how many failed item names get listed verbatim in the post-transfer
# messageBox. This is a display-size safeguard for an extreme selection, not
# a speech/UI output length cap (Section 5.11 does not apply to a wx dialog
# a user navigates line-by-line rather than a string handed to the synth).
MAX_FAILED_ITEMS_DIALOG_ENTRIES = 200


class RobocopyManager:
	def __init__(self, plugin):
		self.plugin = plugin
		self.source_items = []
		self.operation_type = "copy"
		self.active_process = None
		# self.active_process is written from the copy worker thread and
		# read/terminated from cleanup(), which can run on a different
		# thread (e.g. plugin.terminate() during an add-on reload while a
		# copy is still in flight). Without this lock, cleanup() could
		# terminate a stale Popen reference or race the worker thread's
		# own reassignment of it between subprocess attempts.
		self._processLock = threading.Lock()
		self._cancelRequested = False
		self._pauseRequested = False

	def _setActiveProcess(self, process):
		with self._processLock:
			self.active_process = process

	def _getActiveProcess(self):
		with self._processLock:
			return self.active_process

	def _setTransferPaused(self, paused):
		# Remembered as well as applied, so a pause requested between two
		# selected items still holds when the next robocopy process starts.
		self._pauseRequested = paused
		process = self._getActiveProcess()
		if process is not None and process.poll() is None:
			try:
				return setProcessSuspended(process, paused)
			except (OSError, AttributeError) as e:
				log.error(f"Robocopy: could not suspend the transfer: {e}")
				self._pauseRequested = False
				return False
		return True

	def _cancelTransfer(self):
		self._cancelRequested = True
		self._pauseRequested = False
		process = self._getActiveProcess()
		if process is not None and process.poll() is None:
			try:
				setProcessSuspended(process, False)
				process.terminate()
			except (OSError, AttributeError) as e:
				log.debugWarning(f"Robocopy: could not stop the transfer: {e}")

	def _get_explorer_data_via_com_async(self, get_selection, callback):
		# Reuse the plugin's tab-aware resolution instead of spinning up a
		# separate Shell.Application and re-doing an unvalidated hwnd match:
		# that duplicate logic could not tell tabs apart on a Windows 11
		# tabbed Explorer window and would silently return whichever tab's
		# COM entry it happened to enumerate first.
		def afterPath(current_folder):
			if not get_selection:
				callback(current_folder, [])
				return

			def afterSelection(selectedItems, _hwnd):
				paths = [path for _name, path in selectedItems] if selectedItems else []
				callback(current_folder, paths)

			self.plugin._getSelectedItemsAsync(afterSelection)

		self.plugin._getCurrentPathFromExplorerAsync(afterPath)

	def copy(self):
		def handle(_current_folder, paths):
			if not paths:
				tones.beep(200, 150)
				ui.message("No items selected")
				return
			self.source_items = paths
			self.operation_type = "copy"
			tones.beep(440, 150)
			ui.message(f"Robocopy: {len(paths)} items ready")
		self._get_explorer_data_via_com_async(True, handle)

	def move(self):
		def handle(_current_folder, paths):
			if not paths:
				tones.beep(200, 150)
				ui.message("No items selected")
				return
			blockedSources = freezeManager.filterBlocked(paths)
			if blockedSources:
				freezeManager.announceBlocked("move", blockedSources)
				return
			self.source_items = paths
			self.operation_type = "move"
			tones.beep(440, 150)
			ui.message(f"Robocopy: {len(paths)} items ready to move")
		self._get_explorer_data_via_com_async(True, handle)

	def paste(self):
		if not self.source_items:
			tones.beep(200, 150)
			ui.message("Nothing to paste")
			return

		def handle(current_folder, _paths):
			dest_path = current_folder
			if not dest_path:
				dest_path = getattr(self.plugin.manager, "lastExplorerPath", None)
			if not dest_path:
				self.plugin._getCurrentPathFromExplorerAsync(self._finishPaste)
				return
			self._finishPaste(dest_path)

		self._get_explorer_data_via_com_async(False, handle)

	def _finishPaste(self, dest_path):
		if dest_path and freezeManager.isFrozen(dest_path):
			freezeManager.announceBlocked("paste", [dest_path])
			self.source_items = []
			return
		if self.operation_type == "move":
			blockedSources = freezeManager.filterBlocked(self.source_items)
			if blockedSources:
				freezeManager.announceBlocked("move", blockedSources)
				self.source_items = []
				return
		if not dest_path or not os.path.exists(dest_path):
			tones.beep(200, 150)
			ui.message("Destination not found")
			return
		tones.beep(880, 200)
		if self.operation_type != "move":
			freezeManager.unlockCopiesAsync(list(self.source_items), dest_path, time.time(), exactNames=True)
		thread = threading.Thread(
			target=self._run_transfer,
			args=([(source, dest_path) for source in self.source_items], self.operation_type == "move")
		)
		thread.daemon = True
		thread.start()
		self.source_items = []

	def _isRemovableDrive(self, path):
		# Old USB 2/3 flash drives choke on robocopy's multithreaded mode (/MT),
		# which issues many parallel I/O requests their controllers cannot keep up with.
		try:
			driveRoot = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
			driveType = ctypes.windll.kernel32.GetDriveTypeW(driveRoot)
			return driveType == DRIVE_REMOVABLE
		except (OSError, ValueError, AttributeError) as e:
			log.debug(f"Robocopy: drive type check failed: {e}")
			return False

	def _buildRobocopyCommand(self, source, dest, isDir, isMove, useMultiThread, isSlowDrive, logPath):
		if isDir:
			sourceName = os.path.basename(source)
			targetDest = os.path.join(dest, sourceName)
			cmd = ["robocopy", source, targetDest, "/E"]
		else:
			sourceDir = os.path.dirname(source)
			sourceName = os.path.basename(source)
			cmd = ["robocopy", sourceDir, dest, sourceName]
		# /J: unbuffered I/O, avoids cache-related stalls and corruption on slow removable media.
		# Old/slow drives get many SHORT retries (/R high, /W low) instead of the default few
		# long waits: their failures are usually brief controller hiccups rather than the kind
		# of outage a long wait helps with. This is what previously let large multi-file
		# transfers on old USB sticks give up (or take far longer than needed) before finishing.
		if isSlowDrive:
			cmd += ["/R:10", "/W:2", "/J", "/V", "/NP"]
		else:
			cmd += ["/R:5", "/W:5", "/J", "/V", "/NP"]
		if isDir:
			cmd.append("/XJ")
		if useMultiThread:
			cmd.append("/MT:8")
		if isMove:
			cmd.append("/MOVE")
		# Console output uses the OEM code page and loses characters; the Unicode log keeps every name.
		cmd.append(f"/UNILOG:{logPath}")
		return cmd

	def _computeTransferSizes(self, sources):
		"""Metadata-only pass (file sizes only, no content read) to get a real
		total byte count up front, per source. Progress is then reported as
		bytes-copied/bytes-total instead of one tick per top-level selected
		item, which previously meant a single large folder or file sat at 0%
		for the entire copy and only jumped once it finished."""
		perSourceBytes = []
		totalBytes = 0
		for source in sources:
			sourceBytes = 0
			try:
				if os.path.isdir(source):
					for root, dirs, files in os.walk(source):
						for fileName in files:
							try:
								sourceBytes += os.path.getsize(os.path.join(root, fileName))
							except OSError:
								continue
				else:
					sourceBytes = os.path.getsize(source)
			except OSError:
				pass
			perSourceBytes.append(sourceBytes)
			totalBytes += sourceBytes
		return perSourceBytes, totalBytes

	def _measurePathBytes(self, path):
		"""Bounded size check of what has been written to a single
		destination so far - called on a throttle (PROGRESS_MEASURE_INTERVAL)
		so repeatedly walking a growing destination tree doesn't itself add
		meaningful I/O load on the slow drive we're trying to protect."""
		total = 0
		try:
			if os.path.isdir(path):
				for root, dirs, files in os.walk(path):
					for fileName in files:
						try:
							total += os.path.getsize(os.path.join(root, fileName))
						except OSError:
							continue
			elif os.path.isfile(path):
				total = os.path.getsize(path)
		except OSError:
			pass
		return total

	def _createLogFile(self):
		handle, logPath = tempfile.mkstemp(prefix="xPlorerRobocopy", suffix=".log")
		os.close(handle)
		return logPath

	def _readLogLines(self, logPath):
		try:
			with open(logPath, "rb") as logFile:
				raw = logFile.read()
		except OSError as e:
			log.error(f"Robocopy: could not read the transfer log: {e}")
			return []
		encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-16-le"
		return raw.decode(encoding, errors="replace").splitlines(keepends=True)

	def _removeLogFile(self, logPath):
		try:
			os.remove(logPath)
		except OSError as e:
			log.debugWarning(f"Robocopy: could not delete the transfer log: {e}")

	def _extractErrorPaths(self, lines):
		"""Full paths robocopy reported errors for. Retries repeat the same error,
		so each path counts once."""
		paths = {}
		for rawLine in lines:
			errorMatch = ROBOCOPY_ERROR_LINE_RE.search(rawLine)
			if not errorMatch:
				continue
			pathMatch = ROBOCOPY_ERROR_PATH_RE.search(errorMatch.group(1).strip())
			if pathMatch:
				paths.setdefault(pathMatch.group(0).lower(), pathMatch.group(0))
		return list(paths.values())

	def _buildRetryJobs(self, source, destDir, isDir, errorPaths):
		"""(source, destination folder) pairs that repeat only what failed. Falls back
		to the whole selected item when an error cannot be tied to something inside it."""
		wholeItem = [(source, destDir)]
		sourceRoot = source if isDir else os.path.dirname(source)
		targetRoot = os.path.join(destDir, os.path.basename(source)) if isDir else destDir
		jobs = []
		for errorPath in errorPaths:
			relativePath = ""
			for root in (sourceRoot, targetRoot):
				prefix = os.path.join(root, "")
				if errorPath.lower().startswith(prefix.lower()):
					relativePath = errorPath[len(prefix):].rstrip("\\/")
					break
			if not relativePath or (not isDir and relativePath.lower() != os.path.basename(source).lower()):
				return wholeItem
			job = (os.path.join(sourceRoot, relativePath),
					os.path.dirname(os.path.join(targetRoot, relativePath)))
			if job not in jobs:
				jobs.append(job)
		return jobs or wholeItem

	def _saveFailedJobs(self, jobs, isMove):
		tempPath = FAILED_TRANSFERS_FILE + ".tmp"
		try:
			os.makedirs(CONFIG_DIR, exist_ok=True)
			with open(tempPath, "w", encoding="utf-8") as stateFile:
				json.dump({"move": isMove, "items": jobs}, stateFile, indent=2, ensure_ascii=False)
			os.replace(tempPath, FAILED_TRANSFERS_FILE)
		except (OSError, ValueError) as e:
			log.error(f"Robocopy: could not save the failed list: {e}")

	def _loadFailedJobs(self):
		try:
			with open(FAILED_TRANSFERS_FILE, "r", encoding="utf-8") as stateFile:
				state = json.load(stateFile)
			jobs = [(str(source), str(destDir)) for source, destDir in state["items"]]
			return jobs, bool(state["move"])
		except FileNotFoundError:
			return [], False
		except (OSError, ValueError, KeyError, TypeError) as e:
			log.error(f"Robocopy: could not read the failed list: {e}")
			return [], False

	def _clearFailedJobs(self):
		try:
			os.remove(FAILED_TRANSFERS_FILE)
		except FileNotFoundError:
			pass
		except OSError as e:
			log.debugWarning(f"Robocopy: could not delete the failed list: {e}")

	def retryFailed(self):
		jobs, isMove = self._loadFailedJobs()
		if not jobs:
			tones.beep(200, 150)
			ui.message(_("Nothing to copy again"))
			return
		self._startRetry(jobs, isMove)

	def _startRetry(self, jobs, isMove):
		for source, destDir in jobs:
			if freezeManager.isFrozen(destDir):
				freezeManager.announceBlocked("paste", [destDir])
				return
		if isMove:
			blockedSources = freezeManager.filterBlocked([source for source, destDir in jobs])
			if blockedSources:
				freezeManager.announceBlocked("move", blockedSources)
				return
		else:
			for destDir in {destDir for source, destDir in jobs}:
				freezeManager.unlockCopiesAsync(
						[source for source, target in jobs if target == destDir], destDir, time.time(), exactNames=True)
		tones.beep(880, 200)
		threading.Thread(target=self._run_transfer, args=(jobs, isMove, True), daemon=True).start()

	def _buildResultLines(self, failedNames):
		cap = MAX_FAILED_ITEMS_DIALOG_ENTRIES
		lines = [_("Failed ({n}):").format(n=len(failedNames))]
		lines.extend(failedNames[:cap])
		if len(failedNames) > cap:
			lines.append(_("...and {n} more").format(n=len(failedNames) - cap))
		return lines

	def _parseFailedCount(self, lines):
		rows = ROBOCOPY_SUMMARY_ROW_RE.findall("".join(lines))
		if len(rows) < 2:
			return 0
		# Total, Copied, Skipped, Mismatch, FAILED, Extras
		return int(rows[1][4])

	def _reportProgress(self, dlg, target_dest, bytesCompletedBeforeCurrent, totalBytes,
			itemIndex, totalItems, source_name, measureCache, activeWord):
		now = time.monotonic()
		if now - measureCache["time"] >= PROGRESS_MEASURE_INTERVAL_SECONDS:
			measureCache["bytes"] = self._measurePathBytes(target_dest)
			measureCache["time"] = now
		copiedSoFar = bytesCompletedBeforeCurrent + measureCache["bytes"]
		percentage = int((copiedSoFar / totalBytes) * 100) if totalBytes else 0
		# Never claim 100% until the item has actually finished - the exact
		# final byte count on disk can lag the reported percentage slightly.
		percentage = max(0, min(percentage, 99))
		statusText = _("{action} {idx} of {total}: {name}").format(
			action=activeWord, idx=itemIndex, total=totalItems, name=source_name
		)
		wx.CallAfter(dlg.setProgress, percentage, statusText)

	def _run_transfer(self, jobs, is_move, isRetry=False):
		dlg = None
		sources = [source for source, destDir in jobs]
		self._cancelRequested = False
		self._pauseRequested = False
		activeWord = _("Moving") if is_move else _("Copying")
		dialogTitle = _("Moving files") if is_move else _("Copying files")
		dialogReady = threading.Event()

		def create_dlg():
			nonlocal dlg
			try:
				dlg = TransferProgressDialog(
					gui.mainFrame, self._setTransferPaused, self._cancelTransfer,
					title=dialogTitle, groupLabel=_("Transfer progress"), activeStatus=activeWord
				)
				dlg.Show()
				dlg.Raise()
				wx.CallAfter(dlg.focusFirstField)
				wx.CallAfter(ui.message, dialogTitle)
			finally:
				dialogReady.set()
		wx.CallAfter(create_dlg)
		dialogReady.wait(timeout=2.0)

		if dlg:
			wx.CallAfter(dlg.setProgress, 0, _("Calculating total size..."))
		perSourceBytes, totalBytes = self._computeTransferSizes(sources)

		totalItems = len(sources)
		failedItems = []
		failedJobs = []
		succeededCount = 0
		wasCancelled = False
		bytesCompletedBeforeCurrent = 0

		for idx, (source, dest) in enumerate(jobs):
			if self._cancelRequested:
				wasCancelled = True
				break
			source_name = os.path.basename(source)
			is_dir = os.path.isdir(source)
			target_dest = os.path.join(dest, source_name)
			isSlowDrive = self._isRemovableDrive(dest)
			useMultiThread = not isSlowDrive

			# Try once with the drive's normal threading mode; if that attempt
			# fails outright, retry the SAME source single-threaded with the
			# more patient slow-drive retry timing before giving up entirely.
			# This also protects against drives Windows misreports as fixed
			# (e.g. through a generic USB card-reader enclosure) but which are
			# actually old and slow: robocopy's own /MT overload is what most
			# often caused an otherwise-good copy to fail partway through.
			attemptPlan = [(useMultiThread, isSlowDrive)]
			if useMultiThread:
				attemptPlan.append((False, True))

			succeededThisSource = False
			lastAttemptErrors = []
			measureCache = {"bytes": 0, "time": 0.0}

			for attemptMultiThread, attemptSlowTuning in attemptPlan:
				if succeededThisSource or wasCancelled:
					break
				logPath = None

				try:
					logPath = self._createLogFile()
					cmd = self._buildRobocopyCommand(
							source, dest, is_dir, is_move, attemptMultiThread, attemptSlowTuning, logPath)
					startupinfo = subprocess.STARTUPINFO()
					startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
					process = subprocess.Popen(
						cmd,
						stdout=subprocess.DEVNULL,
						stderr=subprocess.DEVNULL,
						startupinfo=startupinfo,
						creationflags=subprocess.CREATE_NO_WINDOW
					)
					self._setActiveProcess(process)
					if self._pauseRequested:
						setProcessSuspended(process, True)

					lastUiUpdateTime = 0.0

					while process.poll() is None:
						if self._cancelRequested:
							wasCancelled = True
							process.terminate()
							break
						now = time.monotonic()
						if dlg and not self._pauseRequested and now - lastUiUpdateTime >= PROGRESS_UI_MIN_INTERVAL_SECONDS:
							lastUiUpdateTime = now
							self._reportProgress(dlg, target_dest, bytesCompletedBeforeCurrent,
									totalBytes, idx + 1, totalItems, source_name, measureCache, activeWord)
						time.sleep(PROCESS_POLL_INTERVAL_SECONDS)

					try:
						process.wait(timeout=10)
					except subprocess.TimeoutExpired:
						process.kill()
						process.wait(timeout=5)
					exit_code = process.returncode

					if wasCancelled:
						break

					logLines = self._readLogLines(logPath)
					lastAttemptErrors = self._extractErrorPaths(logLines)

					if exit_code is not None and exit_code >= 8:
						log.error(f"Robocopy error for {source_name} (exit code: {exit_code})")
						continue

					if exit_code is None:
						log.warning(f"Robocopy for {source_name} finished but exit code is None")

					failedInSummary = self._parseFailedCount(logLines)
					if failedInSummary > 0:
						log.error(f"Robocopy reported {failedInSummary} failed file(s) for {source_name}")
						continue

					if not is_dir and not self._verify_file_copy(source, target_dest):
						log.error(f"Verification failed for {source_name}")
						continue

					log.debug(f"Robocopy success for {source_name} (exit code: {exit_code})")
					succeededThisSource = True

				except (OSError, subprocess.SubprocessError) as e:
					log.exception(f"Robocopy error for {source_name}: {e}")
					continue
				finally:
					if logPath:
						self._removeLogFile(logPath)

			if wasCancelled:
				break

			if succeededThisSource:
				succeededCount += 1
			else:
				failedItems.append(source_name)
				failedJobs.extend(self._buildRetryJobs(source, dest, is_dir, lastAttemptErrors))

			bytesCompletedBeforeCurrent += perSourceBytes[idx]
			if dlg:
				overallPercentage = int((bytesCompletedBeforeCurrent / totalBytes) * 100) if totalBytes else 0
				wx.CallAfter(dlg.setProgress, min(overallPercentage, 100),
						_("Finished {n} of {total}: {name}").format(n=idx + 1, total=totalItems, name=source_name))

		def _closeDialog():
			if dlg:
				dlg.closeDialog()

		if wasCancelled:
			wx.CallAfter(_closeDialog)
			wx.CallAfter(tones.beep, 200, 150)
			core.callLater(0, ui.message, _("Robocopy cancelled"))
			return

		operationHistory = getattr(self.plugin, "operationHistory", None)
		actionWord = _("Moved") if is_move else _("Copied")

		if failedItems:
			# The dialog stays open and switches to a navigable list of just the
			# names that failed, read line by line with the arrows.
			failedNames = [os.path.basename(source) for source, destDir in failedJobs]
			self._saveFailedJobs(failedJobs, is_move)
			wx.CallAfter(tones.beep, 200, 300)
			core.callLater(0, ui.message, _("Robocopy finished. {n} item(s) could not be transferred").format(
					n=len(failedNames)))
			if dlg:
				wx.CallAfter(dlg.showResults, self._buildResultLines(failedNames),
						_("Move again") if is_move else _("Copy again"),
						lambda: self._startRetry(failedJobs, is_move))
			else:
				self._showFailedItemsDialog(failedNames)
			if operationHistory and succeededCount:
				operationHistory.addEntry(_("{action} {n} item(s) to {dest} ({failed} failed)").format(
						action=actionWord, n=succeededCount, dest=dest, failed=len(failedItems)))
		else:
			if isRetry:
				self._clearFailedJobs()
			# Let the progress dialog itself reflect completion before it
			# closes, instead of vanishing straight from the last "Finished
			# n of total" status the moment the loop ends.
			if dlg:
				wx.CallAfter(dlg.setProgress, 100, _("Complete"))
			core.callLater(400, _closeDialog)
			wx.CallAfter(tones.beep, 1760, 300)
			core.callLater(0, ui.message, _("Robocopy complete. {n} item(s) copied").format(n=succeededCount))
			if operationHistory and succeededCount:
				operationHistory.addEntry(_("{action} {n} item(s) to {dest}").format(
						action=actionWord, n=succeededCount, dest=dest))

	def _showFailedItemsDialog(self, failedItems):
		# gui.messageBox's static text is read by NVDA line-by-line via the
		# normal review/object-navigation up/down arrows, which is what
		# gives a blind user actual scrolling access to a list that may run
		# longer than a single spoken announcement could reasonably cover.
		displayItems = failedItems[:MAX_FAILED_ITEMS_DIALOG_ENTRIES]
		listText = "\n".join(displayItems)
		if len(failedItems) > MAX_FAILED_ITEMS_DIALOG_ENTRIES:
			listText += "\n" + _("...and {n} more").format(n=len(failedItems) - MAX_FAILED_ITEMS_DIALOG_ENTRIES)
		message = _("The following {n} item(s) could not be copied:\n\n{items}").format(
				n=len(failedItems), items=listText)

		def _showBox():
			gui.messageBox(message, _("Robocopy: Items That Could Not Be Copied"), wx.OK | wx.ICON_WARNING, gui.mainFrame)
		wx.CallAfter(_showBox)

	def _verify_file_copy(self, source_path, dest_path):
		try:
			if not os.path.exists(dest_path):
				return False
			src_size = os.path.getsize(source_path)
			dst_size = os.path.getsize(dest_path)
			if src_size != dst_size:
				log.warning(f"Size mismatch: {source_path} ({src_size}) vs {dest_path} ({dst_size})")
				return False
			return True
		except OSError as e:
			log.error(f"Verification error: {e}")
			return False

	def cleanup(self):
		process = self._getActiveProcess()
		if process and process.poll() is None:
			try:
				process.terminate()
			except OSError:
				pass


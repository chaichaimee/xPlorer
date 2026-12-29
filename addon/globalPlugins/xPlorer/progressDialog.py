# progressDialog.py

# Screen reader friendly progress dialog shared by compression and Robocopy.

import ctypes
import collections
import time

import ui
import wx
import tones
import addonHandler
from logHandler import log

addonHandler.initTranslation()

_PROCESS_SUSPEND_RESUME = 0x0800
_SPOKEN_PROGRESS_STEP = 10
_BEEP_MIN_INTERVAL_SECONDS = 2.0


def setProcessSuspended(process, suspend):
	kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
	ntdll = ctypes.WinDLL("ntdll")
	kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
	kernel32.OpenProcess.restype = ctypes.c_void_p
	kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
	suspendFunc = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
	suspendFunc.argtypes = [ctypes.c_void_p]
	suspendFunc.restype = ctypes.c_long
	handle = kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, 0, process.pid)
	if not handle:
		return False
	try:
		return suspendFunc(handle) == 0
	finally:
		kernel32.CloseHandle(handle)


class TransferProgressDialog(wx.Dialog):
	"""Screen reader friendly progress: one multi-line text (arrow keys) holding
	status, progress, time elapsed and time remaining, plus Pause/Resume and Cancel.
	The text is refreshed silently; the user reads it by moving the caret."""

	_RATE_WINDOW_SECONDS = 60.0
	_MIN_RECENT_SECONDS = 5.0
	_MIN_ESTIMATE_SECONDS = 2.0

	def __init__(self, parent, onSetPaused, onCancel, title, groupLabel, activeStatus):
		super().__init__(parent, title=title)
		self._groupLabel = groupLabel
		self._activeStatus = activeStatus
		self._onSetPaused = onSetPaused
		self._onCancel = onCancel
		self._percent = 0
		self._status = _("Starting...")
		self._startTime = time.time()
		self._pausedTotal = 0.0
		self._pausedSince = None
		self._lastSpokenStep = 0
		self._lastBeepTime = 0.0
		self._history = collections.deque([(0.0, 0)])
		self._remainingAnchor = None
		self._closed = False
		self._resultMode = False
		self._onRetry = None
		self._initUi()
		self.Bind(wx.EVT_CLOSE, self._onCloseEvent)
		self.Bind(wx.EVT_CHAR_HOOK, self._onKey)
		self._timer = wx.Timer(self)
		self.Bind(wx.EVT_TIMER, self._onTick, self._timer)
		self._timer.Start(1000)

	def _initUi(self):
		mainSizer = wx.BoxSizer(wx.VERTICAL)
		# The label is created right before the text so it becomes its name.
		mainSizer.Add(wx.StaticText(self, label=self._groupLabel), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
		# Not marked read-only so NVDA does not announce that; editing keys are
		# blocked in _onTextKey instead.
		self.infoText = wx.TextCtrl(
			self, value="\n".join(self._rowTexts()), style=wx.TE_MULTILINE | wx.TE_DONTWRAP,
			size=(420, self.GetCharHeight() * 5 + 12)
		)
		self.infoText.SetInsertionPoint(0)
		self.infoText.Bind(wx.EVT_CHAR_HOOK, self._onTextKey)
		mainSizer.Add(self.infoText, 0, wx.EXPAND | wx.ALL, 10)
		buttonSizer = wx.BoxSizer(wx.HORIZONTAL)
		self.pauseButton = wx.Button(self, label=_("Pause"))
		self.pauseButton.Bind(wx.EVT_BUTTON, self._onPauseButton)
		buttonSizer.Add(self.pauseButton, 0, wx.ALL, 5)
		self.retryButton = wx.Button(self)
		self.retryButton.Bind(wx.EVT_BUTTON, self._onRetryButton)
		self.retryButton.Hide()
		buttonSizer.Add(self.retryButton, 0, wx.ALL, 5)
		self.cancelButton = wx.Button(self, wx.ID_CANCEL, label=_("Cancel"))
		self.cancelButton.Bind(wx.EVT_BUTTON, self._onCancelButton)
		buttonSizer.Add(self.cancelButton, 0, wx.ALL, 5)
		mainSizer.Add(buttonSizer, 0, wx.ALIGN_CENTER | wx.ALL, 5)
		self.SetSizer(mainSizer)
		self.Fit()
		self.CentreOnScreen()

	@staticmethod
	def _formatDuration(seconds):
		seconds = max(0, int(seconds))
		hours, rest = divmod(seconds, 3600)
		minutes, secs = divmod(rest, 60)
		return f"{hours}:{minutes:02d}:{secs:02d}"

	def _elapsedSeconds(self):
		now = time.time()
		paused = self._pausedTotal + ((now - self._pausedSince) if self._pausedSince else 0.0)
		return max(0.0, now - self._startTime - paused)

	def _currentRemaining(self, clock):
		# The shown value counts down in step with the working clock, so it moves
		# every second, stands still while paused, and never creeps upwards
		# between progress updates.
		if self._remainingAnchor is None:
			return None
		remaining, anchorClock = self._remainingAnchor
		return max(0.0, remaining - (clock - anchorClock))

	def _updateEstimate(self, clock):
		percent = self._percent
		if percent < 1 or clock < self._MIN_ESTIMATE_SECONDS:
			return
		while len(self._history) > 1 and self._history[1][0] <= clock - self._RATE_WINDOW_SECONDS:
			self._history.popleft()
		baseClock, basePercent = self._history[0]
		overallRate = percent / clock
		rate = overallRate
		if clock - baseClock >= self._MIN_RECENT_SECONDS and percent > basePercent:
			# The slower of the overall and recent speeds: the estimate starts on the
			# high side and settles down to the real time instead of overshooting low.
			rate = min(overallRate, (percent - basePercent) / (clock - baseClock))
		estimate = (100 - percent) / rate
		current = self._currentRemaining(clock)
		# Take a lower estimate at once; follow a higher one only when the work
		# really slowed down, not for small fluctuations.
		if not current or estimate < current or estimate > current * 1.5 + 10:
			self._remainingAnchor = (estimate, clock)

	def _remainingValue(self, clock):
		if self._percent >= 100:
			return self._formatDuration(0)
		current = self._currentRemaining(clock)
		# Out of estimate before the work is done: say so rather than showing a stuck 0:00:00.
		if not current:
			return _("Calculating...")
		return self._formatDuration(current)

	def _rowTexts(self):
		clock = self._elapsedSeconds()
		return [
			_("Status: {value}").format(value=self._status),
			_("Progress: {value}").format(value=f"{self._percent}%"),
			_("Time elapsed: {value}").format(value=self._formatDuration(clock)),
			_("Time remaining: {value}").format(value=self._remainingValue(clock)),
		]

	def _refreshText(self):
		lines = self._rowTexts()
		text = "\n".join(lines)
		if self.infoText.GetValue().replace("\r\n", "\n") == text:
			return
		# ChangeValue and a restored caret raise no speech, so the update stays silent.
		found, column, line = self.infoText.PositionToXY(self.infoText.GetInsertionPoint())
		self.infoText.ChangeValue(text)
		if found:
			line = min(line, len(lines) - 1)
			self.infoText.SetInsertionPoint(self.infoText.XYToPosition(min(column, len(lines[line])), line))

	def _onTextKey(self, event):
		keyCode = event.GetKeyCode()
		if keyCode == wx.WXK_ESCAPE:
			self._requestCancel()
			return
		controlOnly = event.ControlDown() and not event.AltDown()
		editing = (
			keyCode in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, wx.WXK_BACK, wx.WXK_DELETE)
			or (controlOnly and keyCode in (ord("V"), ord("X"), ord("Z"), ord("Y")))
			or (event.GetUnicodeKey() >= 32 and not event.ControlDown() and not event.AltDown()
				and keyCode != wx.WXK_TAB)
		)
		if editing:
			return
		event.Skip()

	def _onTick(self, event):
		if not self._closed and not self._pausedSince:
			self._refreshText()

	def focusFirstField(self):
		try:
			self.infoText.SetFocus()
		except (RuntimeError, AssertionError):
			pass

	def setProgress(self, percent, status):
		if self._closed or self._resultMode:
			return
		previousPercent = self._percent
		self._percent = max(self._percent, percent)
		if not self._pausedSince:
			self._status = status
		if self._percent > previousPercent:
			clock = self._elapsedSeconds()
			self._history.append((clock, self._percent))
			self._updateEstimate(clock)
		self._refreshText()
		# A short beep whenever the percentage advances (at most one per interval),
		# with a pitch that rises as the work gets closer to done.
		now = time.time()
		if self._percent > previousPercent and now - self._lastBeepTime >= _BEEP_MIN_INTERVAL_SECONDS:
			self._lastBeepTime = now
			tones.beep(400 + self._percent * 12, 40)
		step = self._percent - self._percent % _SPOKEN_PROGRESS_STEP
		if step > self._lastSpokenStep:
			self._lastSpokenStep = step
			ui.message(_("Progress: {percent}%").format(percent=step))

	def _onPauseButton(self, event):
		pause = self._pausedSince is None
		try:
			changed = self._onSetPaused(pause)
		except Exception as e:
			log.error(f"xPlorer: pause/resume failed: {e}")
			changed = False
		if not changed:
			ui.message(_("Pause is not available right now"))
			return
		now = time.time()
		if pause:
			self._pausedSince = now
			self.pauseButton.SetLabel(_("Resume"))
			self._status = _("Paused")
			ui.message(_("Paused"))
		else:
			self._pausedTotal += now - self._pausedSince
			self._pausedSince = None
			self.pauseButton.SetLabel(_("Pause"))
			self._status = self._activeStatus
			ui.message(_("Resumed"))
		self._refreshText()

	def _requestCancel(self):
		if self._closed:
			return
		if self._resultMode:
			self.closeDialog()
			return
		self._onCancel()

	def _onCancelButton(self, event):
		self._requestCancel()

	def _onRetryButton(self, event):
		onRetry = self._onRetry
		if self._closed or not onRetry:
			return
		self.closeDialog()
		onRetry()

	def _onCloseEvent(self, event):
		self._requestCancel()

	def _onKey(self, event):
		if event.GetKeyCode() == wx.WXK_ESCAPE:
			self._requestCancel()
			return
		event.Skip()

	def showResults(self, lines, retryLabel=None, onRetry=None):
		"""Replace the progress lines with a result list and keep the dialog open
		until the user closes it."""
		if self._closed:
			return
		self._resultMode = True
		self._timer.Stop()
		self.infoText.ChangeValue("\n".join(lines))
		self.infoText.SetInsertionPoint(0)
		self.pauseButton.Hide()
		if onRetry:
			self._onRetry = onRetry
			self.retryButton.SetLabel(retryLabel)
			self.retryButton.Show()
		self.cancelButton.SetLabel(_("Close"))
		self.infoText.SetMinSize((420, self.GetCharHeight() * 12 + 12))
		self.GetSizer().Layout()
		self.Fit()
		self.CentreOnScreen()
		self.Raise()
		self.focusFirstField()

	def closeDialog(self):
		self._closed = True
		try:
			self._timer.Stop()
			self.Destroy()
		except (RuntimeError, AttributeError):
			pass

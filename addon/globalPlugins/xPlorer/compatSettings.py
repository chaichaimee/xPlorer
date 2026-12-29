# compatSettings.py

# Per-user "Run this program as an administrator" compatibility flag, stored the
# same way the Compatibility tab of the Windows Properties dialog stores it.

import os
import winreg

_LAYERS_KEY = r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"
_RUN_AS_ADMIN = "RUNASADMIN"
# NVDA may run as a 32-bit process; the flag lives in the 64-bit registry view.
_VIEW = winreg.KEY_WOW64_64KEY


def isExecutable(path):
	return bool(path) and path.lower().endswith(".exe") and os.path.isfile(path)


def _readFlags(hive, path):
	try:
		with winreg.OpenKey(hive, _LAYERS_KEY, 0, winreg.KEY_READ | _VIEW) as key:
			data, kind = winreg.QueryValueEx(key, path)
	except FileNotFoundError:
		return []
	if kind != winreg.REG_SZ or not isinstance(data, str):
		return []
	return [flag for flag in data.split() if flag != "~"]


def runAsAdminState(path):
	"""Returns (enabledForCurrentUser, enabledForAllUsers). Raises OSError."""
	path = os.path.normpath(path)
	return (
		_RUN_AS_ADMIN in _readFlags(winreg.HKEY_CURRENT_USER, path),
		_RUN_AS_ADMIN in _readFlags(winreg.HKEY_LOCAL_MACHINE, path),
	)


def setRunAsAdmin(path, enabled):
	"""Sets or clears the flag for the current user, keeping any other flags. Raises OSError."""
	path = os.path.normpath(path)
	flags = _readFlags(winreg.HKEY_CURRENT_USER, path)
	alreadyEnabled = _RUN_AS_ADMIN in flags
	if enabled == alreadyEnabled:
		return
	if enabled:
		flags.append(_RUN_AS_ADMIN)
	else:
		flags = [flag for flag in flags if flag != _RUN_AS_ADMIN]
	access = winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE | _VIEW
	with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _LAYERS_KEY, 0, access) as key:
		if flags:
			winreg.SetValueEx(key, path, 0, winreg.REG_SZ, "~ " + " ".join(flags))
		else:
			try:
				winreg.DeleteValue(key, path)
			except FileNotFoundError:
				pass

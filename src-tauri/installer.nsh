!macro NSIS_HOOK_PREINSTALL
  ; Stop lingering sidecars and clear stale unpacked folders or dev-mode leftovers
  ; in %LOCALAPPDATA%\JARVIS while preserving user state (settings.dat, jarvis.db, logs).
  nsExec::ExecToLog 'taskkill /F /IM jarvis-backend.exe /T'
  nsExec::ExecToLog 'taskkill /F /IM jarvis-agent.exe /T'
  Delete "$INSTDIR\dev-mode.flag"
  RMDir /r "$INSTDIR\jarvis-backend"
  RMDir /r "$INSTDIR\jarvis-agent"
!macroend

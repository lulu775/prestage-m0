' PreStage M0 - hidden launcher for the collector at user logon.
' Task Scheduler calls:
'   wscript.exe //nologo "<repo>\tools\start_prestage.vbs"
' bWaitOnReturn=True keeps the task running while the collector runs, and
' returns the collector exit code so Task Scheduler can restart on failure.
Option Explicit

Dim sh, fso, root, q, cmd, rc, logDir, logFile, f

Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
q = Chr(34)
' .cmd is not an executable: go through cmd.exe. Quote the path for spaces.
cmd = "cmd.exe /c " & q & root & "\tools\start_prestage.cmd" & q

On Error Resume Next
rc = sh.Run(cmd, 0, True)
If Err.Number <> 0 Then
    ' A hidden process that fails to start is invisible; leave one log line.
    logDir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\PreStage"
    If Not fso.FolderExists(logDir) Then fso.CreateFolder(logDir)
    logFile = logDir & "\collector.log"
    Set f = fso.OpenTextFile(logFile, 8, True)
    f.WriteLine "[" & Now & "] launcher error " & Err.Number & ": " & Err.Description
    f.Close
    rc = 1
End If
On Error GoTo 0

WScript.Quit rc
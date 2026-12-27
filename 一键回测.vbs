Option Explicit

Dim fso, shell, env, scriptDir, venvDir, pythonwPath, pluginsDir, binDir

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
venvDir = scriptDir & "\venv"
pythonwPath = venvDir & "\Scripts\pythonw.exe"

If Not fso.FileExists(pythonwPath) Then
    MsgBox "venv\Scripts\pythonw.exe not found. Run the install .bat in this folder first.", 48, "YouLing Backtest"
    WScript.Quit 1
End If

Set env = shell.Environment("PROCESS")
pluginsDir = venvDir & "\Lib\site-packages\PyQt5\Qt5\plugins"
binDir = venvDir & "\Lib\site-packages\PyQt5\Qt5\bin"
If fso.FolderExists(pluginsDir) Then
    env("QT_PLUGIN_PATH") = pluginsDir
    env("QT_QPA_PLATFORM_PLUGIN_PATH") = pluginsDir
    env("PATH") = binDir & ";" & env("PATH")
End If

shell.CurrentDirectory = scriptDir
shell.Run Chr(34) & pythonwPath & Chr(34) & " " & Chr(34) & scriptDir & "\run_rule_backtest.py" & Chr(34), 0, False

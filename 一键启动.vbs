Option Explicit

Dim fso, shell, scriptDir, folder, file, batPath, pythonPath, depsProbe, depsOk, fname

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)

Set folder = fso.GetFolder(scriptDir)

rem 文件名里的中文用 ChrW 拼，不写中文字面量：VBS 按系统 ANSI 代码页解析源码，
rem 英文/日文等非中文 Windows 上中文字面量会变乱码 -> 匹配失败 -> 旧实现会
rem 退化成「随便挑一个 .bat」，可能把「一键卸载.bat」当启动脚本执行。
Dim installName, uninstallMark
installName = ChrW(19968) & ChrW(38190) & ChrW(23433) & ChrW(35013) & ".bat"
uninstallMark = ChrW(21368) & ChrW(36733)

For Each file In folder.Files
    If LCase(file.Name) = LCase(installName) Then
        batPath = file.Path
        Exit For
    End If
Next

If batPath = "" Then
    rem 兜底：任选一个 .bat，但绝不挑卸载脚本
    For Each file In folder.Files
        fname = LCase(file.Name)
        If LCase(fso.GetExtensionName(file.Name)) = "bat" Then
            If InStr(fname, uninstallMark) = 0 Then
                batPath = file.Path
                Exit For
            End If
        End If
    Next
End If

If batPath = "" Then
    MsgBox "No .bat launcher found in this folder.", 48, "YouLing"
    WScript.Quit 1
End If

rem Hide the console only when every runtime dependency is importable;
rem otherwise show it so pip errors and the pause stay visible.
rem Keep this module list in sync with :check_deps in the .bat launcher.
pythonPath = scriptDir & "\venv\Scripts\python.exe"

depsOk = False
If fso.FileExists(pythonPath) Then
    rem 必须真 import 一次，不能只 find_spec：find_spec 只找得到包目录，
    rem PyQt5 的 DLL 加载失败在它眼里也算「装好了」，于是控制台被隐藏、
    rem pip 在后台默默跑几分钟，用户看到的就是「双击没反应」。
    depsProbe = Chr(34) & pythonPath & Chr(34) & " -c " & Chr(34) & _
        "import PyQt5,pyqtgraph,pandas,numpy,mootdx,pytdx,eltdx,apscheduler,pypinyin" & Chr(34)
    On Error Resume Next
    depsOk = (shell.Run(depsProbe, 0, True) = 0)
    On Error Goto 0
End If

If depsOk Then
    shell.Run Chr(34) & batPath & Chr(34), 0, False
Else
    shell.Run Chr(34) & batPath & Chr(34), 1, False
End If

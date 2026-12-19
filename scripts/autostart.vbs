Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
Set wmi = GetObject("winmgmts:\\.\root\cimv2")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
projectDir = fso.GetParentFolderName(scriptDir)
pythonExe = projectDir & "\.venv\Scripts\python.exe"
serverScript = projectDir & "\start_server.py"
clientScript = projectDir & "\start_client.py"

shell.CurrentDirectory = projectDir

If Not fso.FileExists(pythonExe) Then
    WScript.Quit 1
End If

Function IsScriptRunning(targetName)
    Dim procs, p, cmd
    IsScriptRunning = False
    Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name = 'python.exe' OR Name = 'pythonw.exe'")
    For Each p In procs
        cmd = ""
        If Not IsNull(p.CommandLine) Then
            cmd = LCase(p.CommandLine)
        End If
        If InStr(cmd, LCase(targetName)) > 0 And InStr(cmd, LCase(projectDir)) > 0 Then
            IsScriptRunning = True
            Exit Function
        End If
    Next
End Function

If Not IsScriptRunning("start_server.py") Then
    shell.Run """" & pythonExe & """ """ & serverScript & """", 0, False
End If

WScript.Sleep 3000

If Not IsScriptRunning("start_client.py") Then
    shell.Run """" & pythonExe & """ """ & clientScript & """", 0, False
End If

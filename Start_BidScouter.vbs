Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = baseDir
WshShell.Run "pythonw run_server.py", 0, False
WScript.Sleep 2500
WshShell.Run "http://127.0.0.1:7800", 1, False

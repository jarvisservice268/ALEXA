' Menjalankan server Alexa di latar belakang Windows tanpa jendela CMD/terminal.
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = scriptDir
WshShell.Run "pythonw.exe server.py --no-browser", 0, False
MsgBox "Alexa sudah berjalan di latar belakang!" & vbCrLf & "Buka browser ke http://127.0.0.1:8000 (atau IP Wi-Fi / link HTTPS di Android)." & vbCrLf & vbCrLf & "Untuk menghentikan, jalankan hentikan_tole.bat.", 64, "ALEXA INDUSTRIES"

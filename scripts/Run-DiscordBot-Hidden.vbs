Option Explicit

Dim shell, files, runner, command, result
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
runner = files.BuildPath(files.GetParentFolderName(WScript.ScriptFullName), "Run-DiscordBot.ps1")
command = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -File """ & runner & """"
result = shell.Run(command, 0, True)
WScript.Quit result

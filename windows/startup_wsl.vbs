' Start sshd inside WSL (Ubuntu) at Windows logon.
' Runs as root via "wsl -u root", so no sudo password / NOPASSWD setup is needed.
' Install: copy this file to  %APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
'          (Win+R -> shell:startup)
' Log:     %LOCALAPPDATA%\wsl-sshd-start.log
'
' Note: the summary line is written AFTER the wsl call on purpose. Starting a
' WSL1 instance discards not-yet-flushed writes to files opened before it,
' so anything written prior to the call can vanish.
Option Explicit

Dim sh, fso, distro, logPath, cmd, rc, f, t0
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

distro = "Debian"       ' must match one of the names from:  wsl -l -v
logPath = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\wsl-sshd-start.log"

cmd = "cmd.exe /c wsl.exe -d " & distro _
    & " -u root -e /usr/sbin/service ssh start 1>>""" & logPath & """ 2>&1"

t0 = Now
rc = sh.Run(cmd, 0, True)   ' 0 = hidden window, True = wait for completion

Set f = fso.OpenTextFile(logPath, 8, True)
f.WriteLine "[" & t0 & " -> " & Now & "] rc=" & rc
f.Close


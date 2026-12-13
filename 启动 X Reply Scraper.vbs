Option Explicit

Dim fso, shell, scriptDir, launcherPath, pyw, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
launcherPath = fso.BuildPath(scriptDir, "launcher.pyw")

Function HasDeps(pyExe)
    On Error Resume Next
    Dim c, code
    c = """" & pyExe & """ -c ""import fastapi, uvicorn, playwright, pydantic"""
    code = shell.Run(c, 0, True)
    If Err.Number <> 0 Then
        HasDeps = False
        Err.Clear
    Else
        HasDeps = (code = 0)
    End If
    On Error GoTo 0
End Function

Function FindPythonW()
    Dim localApp, progFiles, vers, v, pyDir, pyExe, pywExe
    Dim venvs, vn
    localApp = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%")
    progFiles = shell.ExpandEnvironmentStrings("%ProgramFiles%")

    ' 1. Prefer project virtualenv
    venvs = Array(".venv", "venv", "env")
    For Each vn In venvs
        pyExe = scriptDir & "\" & vn & "\Scripts\python.exe"
        pywExe = scriptDir & "\" & vn & "\Scripts\pythonw.exe"
        If fso.FileExists(pywExe) And HasDeps(pyExe) Then
            FindPythonW = pywExe
            Exit Function
        End If
    Next

    ' 2. Check common Windows Python installs and verify required deps
    vers = Array("310", "311", "312", "313", "314")
    For Each v In vers
        pyDir = progFiles & "\Python" & v
        pyExe = pyDir & "\python.exe"
        pywExe = pyDir & "\pythonw.exe"
        If fso.FileExists(pywExe) And HasDeps(pyExe) Then
            FindPythonW = pywExe
            Exit Function
        End If
        pyDir = localApp & "\Programs\Python\Python" & v
        pyExe = pyDir & "\python.exe"
        pywExe = pyDir & "\pythonw.exe"
        If fso.FileExists(pywExe) And HasDeps(pyExe) Then
            FindPythonW = pywExe
            Exit Function
        End If
    Next

    ' 3. Fallback to pythonw on PATH
    FindPythonW = "pythonw.exe"
End Function

pyw = FindPythonW()
shell.CurrentDirectory = scriptDir
cmd = """" & pyw & """ """ & launcherPath & """"
shell.Run cmd, 0, False

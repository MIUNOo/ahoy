; SPDX-License-Identifier: AGPL-3.0-only
; Inno Setup script for Ahoy on Windows (built by windows/build-installer.ps1, Inno Setup 6).
;
; A per-user install: no administrator rights, nothing outside the user's profile.
;   program files   %LOCALAPPDATA%\Programs\Ahoy     (replaced on every install, removed on uninstall)
;   settings, data  %LOCALAPPDATA%\Ahoy              (never touched by Setup; see [Code] below)
;
; The Start Menu entries run the bundled Python directly (python.exe -I -m ahoy_launcher ...):
; no script files, so nothing depends on the PowerShell execution policy.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef AppBuild
  #define AppBuild "0"
#endif
#ifndef AppCommit
  #define AppCommit "dev"
#endif
#ifndef StageDir
  #define StageDir "..\..\build\windows-installer\stage"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\build\windows-installer"
#endif
#ifndef OutputName
  #define OutputName "Ahoy-Setup"
#endif

#define Launcher "-I -m ahoy_launcher"

[Setup]
AppId={{6B0C2A5E-3F0B-4E61-9C55-2D7A1E0F9A31}
AppName=Ahoy
AppVersion={#AppVersion}
AppVerName=Ahoy {#AppVersion} (build {#AppBuild}, {#AppCommit})
AppPublisher=Ahoy
VersionInfoVersion={#AppVersion}.{#AppBuild}
VersionInfoDescription=Ahoy Setup
DefaultDirName={localappdata}\Programs\Ahoy
DisableDirPage=yes
DefaultGroupName=Ahoy
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
; "normal" with four threads: the bundle is about 600 MB, most of it one already compressed program
; (the Claude CLI inside claude-agent-sdk); "max" would take minutes longer for a few MB.
Compression=lzma2/normal
LZMANumBlockThreads=4
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=Ahoy
UninstallDisplayIcon={app}\ahoy.ico
CloseApplications=no
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[InstallDelete]
; An older version's files must not linger next to the new ones.
Type: filesandordirs; Name: "{app}\python"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Ahoy"; Filename: "{app}\python\python.exe"; Parameters: "{#Launcher}"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Start Ahoy and show the pairing code"
Name: "{group}\Ahoy pairing code"; Filename: "{app}\python\python.exe"; Parameters: "{#Launcher} pair"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Show the pairing code for the iPhone again"
Name: "{group}\Ahoy folders"; Filename: "{app}\python\python.exe"; Parameters: "{#Launcher} folders"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Choose the folders the agent may work in"
Name: "{group}\Stop Ahoy"; Filename: "{app}\python\python.exe"; Parameters: "{#Launcher} stop"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Stop Ahoy"
Name: "{group}\Uninstall Ahoy"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\python\python.exe"; Parameters: "{#Launcher}"; WorkingDir: "{app}"; Description: "Start Ahoy now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
; Stop a running Ahoy (and its services) before the files are removed.
Filename: "{app}\python\python.exe"; Parameters: "{#Launcher} stop --quiet"; WorkingDir: "{app}"; Flags: runhidden; RunOnceId: "StopAhoy"

[UninstallDelete]
; Everything in the program folder, including files Python wrote there. The settings folder is elsewhere.
Type: filesandordirs; Name: "{app}"

[Code]
// Installing over a running copy: stop it first, so no file is in use.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  Python: String;
begin
  Result := '';
  Python := ExpandConstant('{app}\python\python.exe');
  if FileExists(Python) then
    Exec(Python, '{#Launcher} stop --quiet', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

// Uninstalling removes the program. The settings folder (connection secret, list of folders, task
// history, logs) is kept unless the person says otherwise; a silent uninstall never asks and keeps it.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\Ahoy');
    if DirExists(DataDir) and (not UninstallSilent) then
    begin
      if MsgBox('Ahoy has been removed.' + #13#10 + #13#10 +
                'Do you also want to delete your Ahoy settings and data?' + #13#10 + DataDir + #13#10 + #13#10 +
                'This deletes the connection secret (the phone must be paired again), the list of folders, the task history and the logs.' + #13#10 +
                'Choose No to keep them for a later install.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;

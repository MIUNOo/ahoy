; SPDX-License-Identifier: AGPL-3.0-only
; Inno Setup script for Ahoy on Windows (built by windows/build-installer.ps1, Inno Setup 6).
;
; A per-user install: no administrator rights.
;   program files   %LOCALAPPDATA%\Programs\Ahoy     unless the user chooses another folder on the
;                                                    "Select Destination Location" page (or /DIR=).
;                                                    Replaced on every install, removed on uninstall.
;   settings, data  %LOCALAPPDATA%\Ahoy              always here, whatever the install folder is
;                                                    (never touched by Setup; see [Code] below)
;
; Choosing the folder, and what Setup makes sure of ([Code]):
;   - A new or empty folder, or a folder that already holds Ahoy. Never a folder with other files in
;     it: Setup replaces the "python" folder inside the install folder.
;   - Not the settings folder, and not a folder the account cannot write to (Setup never asks for
;     administrator rights; it says so and lets the user choose again).
;   - Installing again goes to the folder of the copy that is there (the page is not shown, the
;     folder is listed on the Ready page; /DIR= is ignored then). To move Ahoy, uninstall it first.
;   - The uninstaller removes only what Setup put there and the "python" folder, not other files.
;
; The Start Menu entries run the bundled Python directly, with no script files in between, so
; nothing depends on the PowerShell execution policy:
;   Ahoy            pythonw.exe -I -m ahoy_launcher gui    the window and the tray icon; no console window
;   Ahoy (console)  python.exe  -I -m ahoy_launcher        the same services in a console window, for
;                                                          troubleshooting (and what the CI smoke test drives)
;
; "Start at sign-in" is a switch in the Ahoy window (off by default). It writes one value under the
; user's Run key; the uninstaller removes that value (see [Code]).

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
; Shown on a first install; when Ahoy is installed already its folder is used and listed on the Ready page.
DisableDirPage=auto
AlwaysShowDirOnReadyPage=yes
UsePreviousAppDir=yes
; Setup checks the folder itself (DirProblem below), with its own words.
DirExistsWarning=no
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
; Entries of the console-only version: the window does all of this now.
Type: files; Name: "{group}\Ahoy pairing code.lnk"
Type: files; Name: "{group}\Ahoy folders.lnk"
Type: files; Name: "{group}\Stop Ahoy.lnk"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Ahoy"; Filename: "{app}\python\pythonw.exe"; Parameters: "{#Launcher} gui"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Open Ahoy"
Name: "{group}\Ahoy (console)"; Filename: "{app}\python\python.exe"; Parameters: "{#Launcher}"; WorkingDir: "{app}"; IconFilename: "{app}\ahoy.ico"; Comment: "Run Ahoy in a console window (troubleshooting)"
Name: "{group}\Uninstall Ahoy"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: "{#Launcher} gui"; WorkingDir: "{app}"; Description: "Start Ahoy now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
; Stop a running Ahoy (and its services) before the files are removed.
Filename: "{app}\python\python.exe"; Parameters: "{#Launcher} stop --quiet"; WorkingDir: "{app}"; Flags: runhidden; RunOnceId: "StopAhoy"

[UninstallDelete]
; The bundled Python, including files Python wrote there. Only this folder: the install folder is
; the user's choice, and nothing else in it is deleted that Setup did not put there. Setup removes
; the files it installed and then the install folder itself when it is empty.
Type: filesandordirs; Name: "{app}\python"
; The browser profile of the Ahoy window (its size and position; no settings of the user).
Type: filesandordirs; Name: "{localappdata}\Ahoy\run\window-profile"

[Code]
const
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{6B0C2A5E-3F0B-4E61-9C55-2D7A1E0F9A31}_is1';

// Where the installed copy is, or '' when there is none.
function PreviousAppDir(): String;
var
  Found: String;
begin
  Result := '';
  if RegQueryStringValue(HKEY_CURRENT_USER, UninstallKey, 'Inno Setup: App Path', Found) then
    Result := RemoveBackslashUnlessRoot(Found);
end;

// Does this folder hold Ahoy (so that installing into it is an update)?
function IsAhoyDir(Dir: String): Boolean;
begin
  Result := FileExists(AddBackslash(Dir) + 'python\python.exe') and FileExists(AddBackslash(Dir) + 'ahoy.ico');
end;

function DirIsEmpty(Dir: String): Boolean;
var
  Found: TFindRec;
begin
  Result := True;
  if FindFirst(AddBackslash(Dir) + '*', Found) then
  try
    repeat
      if (Found.Name <> '.') and (Found.Name <> '..') then
      begin
        Result := False;
        break;
      end;
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

// Is Child the folder Parent or inside it? (Windows paths: case does not matter.)
function IsInside(Child, Parent: String): Boolean;
begin
  Child := AddBackslash(Lowercase(Child));
  Parent := AddBackslash(Lowercase(Parent));
  Result := Copy(Child, 1, Length(Parent)) = Parent;
end;

// Can this account create the folder and write a file into it? Leaves nothing behind.
function CanWriteTo(Dir: String): Boolean;
var
  Created: Boolean;
  Probe: String;
begin
  Created := not DirExists(Dir);
  if Created and not ForceDirectories(Dir) then
  begin
    Result := False;
    exit;
  end;
  Probe := AddBackslash(Dir) + 'ahoy-setup-write-test.tmp';
  Result := SaveStringToFile(Probe, 'x', False);
  if Result then
    DeleteFile(Probe);
  if Created then
    RemoveDir(Dir);
end;

// Why Ahoy cannot be installed into this folder, in words for the user; '' when it can.
function DirProblem(Dir: String): String;
var
  Settings: String;
begin
  Result := '';
  Dir := RemoveBackslashUnlessRoot(Dir);
  Settings := ExpandConstant('{localappdata}\Ahoy');
  if IsInside(Dir, Settings) then
    Result := 'This is the folder where Ahoy keeps your settings and data:' + #13#10 + Settings + #13#10 + #13#10 +
              'Choose another folder for the program.'
  else if DirExists(Dir) and (not DirIsEmpty(Dir)) and (not IsAhoyDir(Dir)) then
    Result := 'This folder already contains other files:' + #13#10 + Dir + #13#10 + #13#10 +
              'Choose an empty folder or a new one, for example a folder named Ahoy inside it.'
  else if not CanWriteTo(Dir) then
    Result := 'Your account cannot write to this folder:' + #13#10 + Dir + #13#10 + #13#10 +
              'Ahoy is installed for your account only and does not ask for administrator rights. ' +
              'Choose a folder you can write to, for example the one Setup suggested.';
end;

// Installing again: always into the folder of the copy that is there, whatever /DIR= says, so that
// there are never two copies. Also says on the page where the settings stay.
procedure InitializeWizard();
var
  Previous: String;
  Note: TNewStaticText;
begin
  Previous := PreviousAppDir();
  if (Previous <> '') and IsAhoyDir(Previous) then
  begin
    if CompareText(RemoveBackslashUnlessRoot(WizardDirValue), Previous) <> 0 then
      Log('Ahoy is already installed in ' + Previous + ': installing there, not in ' + WizardDirValue);
    WizardForm.DirEdit.Text := Previous;
  end;
  Note := TNewStaticText.Create(WizardForm);
  Note.Parent := WizardForm.SelectDirPage;
  Note.Left := WizardForm.DirEdit.Left;
  Note.Top := WizardForm.DirEdit.Top + WizardForm.DirEdit.Height + ScaleY(20);
  Note.Width := WizardForm.DirEdit.Width + WizardForm.DirBrowseButton.Width;
  Note.AutoSize := False;
  Note.WordWrap := True;
  Note.Height := ScaleY(48);
  Note.Caption := 'Your settings and data (the connection token, the list of allowed folders, the task history) ' +
                  'are kept in ' + ExpandConstant('{localappdata}\Ahoy') + ', whichever folder you choose here.';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: String;
begin
  Result := True;
  // A silent install has nobody to choose again: PrepareToInstall refuses it with the same words.
  if (CurPageID = wpSelectDir) and (not WizardSilent) then
  begin
    Problem := DirProblem(WizardDirValue);
    if Problem <> '' then
    begin
      MsgBox(Problem, mbError, MB_OK);
      Result := False;
    end;
  end;
end;

// Before anything is copied. The folder is checked here as well: a silent install (/DIR=) never
// sees the page. Then: installing over a running copy stops it first, so no file is in use.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  Python: String;
begin
  Result := DirProblem(ExpandConstant('{app}'));
  if Result <> '' then
    exit;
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
  // "Start at sign-in" (ahoy_launcher.autostart): the value would point at a program that is gone.
  if CurUninstallStep = usUninstall then
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Ahoy');
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\Ahoy');
    if DirExists(DataDir) and (not UninstallSilent) then
    begin
      if MsgBox('Ahoy has been removed.' + #13#10 + #13#10 +
                'Do you also want to delete your Ahoy settings and data?' + #13#10 + DataDir + #13#10 + #13#10 +
                'This deletes the connection token (the phone must be paired again), the list of folders, the task history and the logs.' + #13#10 +
                'Choose No to keep them for a later install.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;

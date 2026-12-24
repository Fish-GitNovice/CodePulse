; CodePulse Windows Installer (per-user, no administrator elevation required)

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{8D6B8E5C-4B6E-4D1F-9B6B-7E91A5F30101}
AppName=CodePulse
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppPublisher=CodePulse
AppPublisherURL=https://github.com/Fish-GitNovice/CodePulse
DefaultDirName={localappdata}\Programs\CodePulse
DefaultGroupName=CodePulse
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
SetupIconFile=..\src\codepulse\assets\codepulse.ico
UninstallDisplayIcon={app}\CodePulse.exe
OutputDir=..\dist\installer
OutputBaseFilename=CodePulse-Setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked

[Files]
Source: "..\dist\CodePulse\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\CodePulse"; Filename: "{app}\CodePulse.exe"
Name: "{autodesktop}\CodePulse"; Filename: "{app}\CodePulse.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\CodePulse.exe"; Description: "Launch CodePulse"; Flags: nowait postinstall skipifsilent

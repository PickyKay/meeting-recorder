; 윈도우 설치 파일: ISCC /DAppVersion=1.4.0 packaging\windows\installer.iss
;   → build\MeetingRecorder-Setup-<버전>.exe
; 관리자 권한 없이 사용자 폴더(%LOCALAPPDATA%\Programs\MeetingRecorder)에 설치한다.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6C1C4B4E-6E0E-4C7B-9B53-6A1E0B7E5D21}
AppName=미팅 녹취
AppVersion={#AppVersion}
AppPublisher=MeetingRecorder
DefaultDirName={localappdata}\Programs\MeetingRecorder
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\build
OutputBaseFilename=MeetingRecorder-Setup-{#AppVersion}
SetupIconFile=..\..\build\icon.ico
UninstallDisplayIcon={app}\MeetingRecorder.exe
UninstallDisplayName=미팅 녹취
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
#if FileExists(AddBackslash(CompilerPath) + "Languages\Korean.isl")
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
#else
Name: "english"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "autostart"; Description: "윈도우를 켤 때 자동으로 실행 (추천: 단축키로 바로 녹음)"
Name: "desktopicon"; Description: "바탕 화면에 바로 가기 만들기"

[Files]
Source: "..\..\dist\MeetingRecorder\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion createallsubdirs

[Icons]
Name: "{autoprograms}\미팅 녹취"; Filename: "{app}\MeetingRecorder.exe"
Name: "{autodesktop}\미팅 녹취"; Filename: "{app}\MeetingRecorder.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "MeetingRecorder"; ValueData: """{app}\MeetingRecorder.exe"" --background"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\MeetingRecorder.exe"; Description: "미팅 녹취 실행"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM MeetingRecorder.exe"; Flags: runhidden; RunOnceId: "StopApp"

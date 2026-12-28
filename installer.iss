; Inno Setup 6 Script for Egyptian Pharma Procurement Optimizer
; /DModernTest builds the modern window as a separate app that installs next to the released one
#ifdef ModernTest
  #define MyAppName "Egyptian Pharma Optimizer (Modern Test)"
  #define MyAppExeName "EgyptianPharmaOptimizerModernTest.exe"
  #define MyAppId "{{7B0E6C52-3F1D-4C8A-9E57-2A64D1B8F093}"
  #define MyAppDir "EgyptianPharmaOptimizerModernTest"
  #define MyAppMutex "EgyptianPharmaOptimizerModernTest_AppMutex"
  #define AppBuildDir "dist\EgyptianPharmaOptimizerModernTest"
#else
  #define MyAppName "Egyptian Pharma Procurement Optimizer"
  #define MyAppExeName "EgyptianPharmaOptimizer.exe"
  #define MyAppId "{{D3E4F5A6-1234-4567-89AB-CDEF01234567}"
  #define MyAppDir "EgyptianPharmaOptimizer"
  #define MyAppMutex "EgyptianPharmaOptimizer_AppMutex"
#endif
#define MyAppArabicName "نظام المشتريات الصيدلانية"
#define MyAppVersion "2.7.5"
#ifndef AppBuildDir
  #define AppBuildDir "dist\EgyptianPharmaOptimizer"
#endif
#ifndef SetupCompression
  #define SetupCompression "lzma2/ultra64"
#endif
#define MyAppPublisher "Pharma Tech Solutions"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppDir}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
OutputDir=dist_installer
#ifdef ModernTest
OutputBaseFilename=EgyptianPharmaOptimizerModernTest_Setup
#else
OutputBaseFilename=EgyptianPharmaOptimizer_Setup_v{#MyAppVersion}
#endif
SetupIconFile=assets\app.ico
Compression={#SetupCompression}
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
AppMutex={#MyAppMutex}
CloseApplications=yes
RestartApplications=yes
DisableProgramGroupPage=yes
UsePreviousAppDir=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#AppBuildDir}\*"; DestDir: "{app}"; Excludes: "*.bak,*.db-wal,*.db-shm,*.log"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall

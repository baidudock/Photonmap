; -*- coding: utf-8 -*-
; PhotonMap 安装脚本（Inno Setup 6）
; 用法：ISCC.exe packaging\photonmap.iss
; 输出：dist\PhotonMap_Setup_<MyAppVersion>.exe（版本号只在本文件的 MyAppVersion 定义）
;
; 升级安装时要知道的三件事（都是实测踩出来的）：
;   1. AppId 固定，0.1.0 与 0.2.4 用同一个 —— Inno 会删掉旧的卸载注册键再写新的
;      （日志里能看到 "Deleting uninstall key left over from previous non administrative install."）。
;      升级是**覆盖式**的：同名文件被换掉，但旧版本独有的文件不会被清理，
;      跨大版本升级时可能残留。
;   2. 安装器会往 HKCU\Software\PhotonMap 写 InstallDir。下次再装时 Inno
;      会沿用这个记录 —— **/DIR 传了也不一定生效**。所以测安装包时，
;      要么先清掉这个键，要么装完核对文件到底落在哪
;      （给安装器加 /LOG=<路径>，日志里每个文件的 Dest filename 都写着）。
;   3. [Registry] 那两条 InstallDir/Version 不会在卸载时被删（uninsdeletekey
;      只作用于键本身），卸载后还留着旧路径。
;
; 装完到底能不能用，用 .\tools\smoke_install.ps1 验（装 → 模板 → 服务 → API → 导出）。

#define MyAppName "PhotonMap"
#define MyAppDisplayName "PhotonMap 照片地图"
#define MyAppVersion "0.2.15"
#define MyAppPublisher "BaiduDock"
#define MyAppExeName "PhotonMap.exe"
#define MyAppIcon "app.ico"

[Setup]
AppId={{8F2C4A17-5D3E-4B6A-9C1D-7E0A2B3F4C55}
AppName={#MyAppDisplayName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppDisplayName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppCopyright=Copyright (C) 2026 {#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppDisplayName}
AllowNoIcons=yes
; 路径相对于本 .iss 文件所在目录
OutputDir=..\dist
OutputBaseFilename=PhotonMap_Setup_{#MyAppVersion}
; 安装程序图标
SetupIconFile={#MyAppIcon}
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppDisplayName} {#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; 普通用户即可安装，不需要管理员权限
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible

; 安装程序文件属性（右键 → 属性 → 详细信息）
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppDisplayName} 安装程序
VersionInfoProductName={#MyAppDisplayName}
VersionInfoProductVersion={#MyAppVersion}
VersionInfoCopyright=Copyright (C) 2026 {#MyAppPublisher}

[Languages]
; 简体中文语言包随仓库走（packaging\languages\），不联网下载、
; 也不往编译器安装目录里塞文件——第三方 .isl 里可以写 [Run]，
; 那是会被安装器执行的，装到编译器目录等于把代码交给第三方。
Name: "chinesesimp"; MessagesFile: "languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; 整个目录版程序（含 _internal 依赖和模板）
Source: "..\dist\PhotonMap\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 附带图标，供快捷方式使用
Source: "{#MyAppIcon}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppDisplayName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppIcon}"
Name: "{group}\{cm:UninstallProgram,{#MyAppDisplayName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppDisplayName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppIcon}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\{#MyAppName}"; ValueType: string; ValueName: "InstallDir"; ValueData: "{app}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\{#MyAppName}"; ValueType: string; ValueName: "Version"; ValueData: "{#MyAppVersion}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppDisplayName}}"; Flags: nowait postinstall skipifsilent

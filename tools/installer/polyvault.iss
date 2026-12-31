; PolyVault 3D — Per-user Windows Installer (Inno Setup 6, no admin rights required)
; Built via tools/build_installer.ps1 (supports side-by-side General + Radiology editions)

#ifndef AppName
  #define AppName "PolyVault 3D"
#endif
#ifndef AppVersion
  #define AppVersion "2.7.4"
#endif
#ifndef OutputBaseName
  #define OutputBaseName "PolyVault3D-" + AppVersion + "-setup"
#endif
#ifdef IsRadiology
  #define AppIdVal "{{B7E42F19-3C8A-4E6D-9F21-8A5D7C3E1B94}"
  #define DirNameVal "PolyVault3D-Radiology"
#else
  #define AppIdVal "{{9A3C8B14-6E2F-4D7A-8B51-2C4E9F10A372}"
  #define DirNameVal "PolyVault3D"
#endif
#define Root ".." + "\.."

[Setup]
AppId={#AppIdVal}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=DrFreeman001
AppPublisherURL=https://github.com/DrFreeman001/polyvault-3d
AppSupportURL=https://github.com/DrFreeman001/polyvault-3d/issues
DefaultDirName={autopf}\{#DirNameVal}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
LicenseFile={#Root}\LICENSE
SetupIconFile={#Root}\docs\assets\polyvault.ico
OutputDir={#Root}\dist
OutputBaseFilename={#OutputBaseName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\PolyVault3D.exe
UninstallDisplayName={#AppName} {#AppVersion}

[Languages]
Name: "fr"; MessagesFile: "compiler:Languages\French.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
fr.MenuOpen=Ouvrir dans PolyVault 3D
en.MenuOpen=Open in PolyVault 3D
fr.MenuOpenRad=Ouvrir dans PolyVault 3D Radiology
en.MenuOpenRad=Open in PolyVault 3D Radiology
fr.MenuDraco=Compresser en Draco (.drc) avec PolyVault 3D
en.MenuDraco=Compress to Draco (.drc) with PolyVault 3D
fr.ContextMenu=Ajouter au menu clic droit de l'Explorateur Windows
en.ContextMenu=Add to Windows Explorer right-click menu
fr.ExplorerThumbs=Activer les miniatures 3D dans l'Explorateur Windows (.drc, .step, .3mf, .stl)
en.ExplorerThumbs=Enable 3D thumbnails in Windows Explorer (.drc, .step, .3mf, .stl)

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "contextmenu"; Description: "{cm:ContextMenu}"
#ifndef IsRadiology
Name: "explorerthumbs"; Description: "{cm:ExplorerThumbs}"
#endif

[Files]
Source: "{#Root}\dist\PolyVault3D\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifndef IsRadiology
Source: "{#Root}\build\win_thumb\PolyVaultThumbProvider.dll"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
#endif
Source: "{#Root}\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Root}\THIRD_PARTY_NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\PolyVault3D.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\PolyVault3D.exe"; Tasks: desktopicon

[Registry]
#ifdef IsRadiology
; Radiology Edition Explorer Right-Click Context Menu (HKCU, non-conflicting keys)
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dicom\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dicom\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pano\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pano\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.rvg\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.rvg\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
#else
; General Edition Explorer Right-Click Context Menu (HKCU)
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.drc\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.drc\shell\polyvault3d.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.drc\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stl\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stl\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stl\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stl\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stl\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.obj\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.obj\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.obj\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.ply\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.ply\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.ply\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.3mf\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.3mf\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.3mf\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.3mf\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.3mf\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.step\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.step\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.step\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.step\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.step\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stp\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stp\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stp\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stp\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.stp\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpen}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --open-path ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d.draco"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuDraco}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d.draco"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVault3D.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d.draco\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVault3D.exe"" --compress-draco ""%1"""; Tasks: contextmenu

; Native Explorer 3D Thumbnail Provider COM Registration (HKCU, skips ShellEx when Explorer Draco STEP Preview is active)
Root: HKCU; Subkey: "Software\PolyVault3D\ThumbProvider"; ValueType: string; ValueName: "CommandPrefix"; ValueData: """{app}\PolyVault3D.exe"""; Tasks: explorerthumbs; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\CLSID\{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; ValueType: string; ValueName: ""; ValueData: "PolyVault 3D Explorer Thumbnail Provider"; Tasks: explorerthumbs; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\CLSID\{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}\InprocServer32"; ValueType: string; ValueName: ""; ValueData: "{app}\PolyVaultThumbProvider.dll"; Tasks: explorerthumbs
Root: HKCU; Subkey: "Software\Classes\CLSID\{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}\InprocServer32"; ValueType: string; ValueName: "ThreadingModel"; ValueData: "Apartment"; Tasks: explorerthumbs
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.drc\ShellEx\{{E357FCCD-A995-4576-B01F-234630154E96}"; ValueType: string; ValueName: ""; ValueData: "{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; Tasks: explorerthumbs; Check: not HasExplorerDracoPreview; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.step\ShellEx\{{E357FCCD-A995-4576-B01F-234630154E96}"; ValueType: string; ValueName: ""; ValueData: "{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; Tasks: explorerthumbs; Check: not HasExplorerDracoPreview; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.stp\ShellEx\{{E357FCCD-A995-4576-B01F-234630154E96}"; ValueType: string; ValueName: ""; ValueData: "{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; Tasks: explorerthumbs; Check: not HasExplorerDracoPreview; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.3mf\ShellEx\{{E357FCCD-A995-4576-B01F-234630154E96}"; ValueType: string; ValueName: ""; ValueData: "{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; Tasks: explorerthumbs; Check: not HasExplorerDracoPreview; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.stl\ShellEx\{{E357FCCD-A995-4576-B01F-234630154E96}"; ValueType: string; ValueName: ""; ValueData: "{{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"; Tasks: explorerthumbs; Check: not HasExplorerDracoPreview; Flags: uninsdeletekey
#endif

[Run]
Filename: "{app}\PolyVault3D.exe"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[Code]
function HasExplorerDracoPreview: Boolean;
begin
  Result := RegKeyExists(HKCU, 'Software\Classes\CLSID\{47E7A10B-10E8-4648-A385-849CBAB949F0}\InprocServer32');
end;

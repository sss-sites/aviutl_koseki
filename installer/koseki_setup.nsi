; Aviutl戸籍謄本 Windows セットアップ
;
; - セットアップ時に aviutl.exe / aviutl2.exe を選ぶ（どちらか一方でも、両方でもよい）
; - koseki.exe と設定ファイル koseki.json は、選択した実行ファイルと同じフォルダに配置する
; - 既に koseki.json がある場合は上書きせず、koseki.exe だけ更新する
; - 編集時間記録プラグイン measure.auf（初代用）/ measure.aux2（AviUtl2用）を追加する
; - デスクトップショートカットを作るか選べる

!include "MUI2.nsh"
!include "nsDialogs.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "StrFunc.nsh"

${Using:StrFunc} StrRep

!ifndef APP_VERSION
  !define APP_VERSION "1.0.0"
!endif
!ifndef PAYLOAD_EXE
  !define PAYLOAD_EXE "..\dist\koseki.exe"
!endif
!ifndef OUTPUT_SETUP
  !define OUTPUT_SETUP "..\dist\koseki_setup.exe"
!endif
!ifndef MEASURE_AUF
  !define MEASURE_AUF "..\dist\measure.auf"
!endif
!ifndef MEASURE_AUX2
  !define MEASURE_AUX2 "..\dist\measure.aux2"
!endif
!ifndef ICON_PATH
  !define ICON_PATH "assets\koseki.ico"
!endif
!ifndef LICENSE_PATH
  !define LICENSE_PATH "assets\license.txt"
!endif

Name "Aviutl戸籍謄本"
OutFile "${OUTPUT_SETUP}"
Unicode True
RequestExecutionLevel user
SetCompressor /SOLID lzma
BrandingText "Aviutl戸籍謄本"
ShowInstDetails show
ShowUninstDetails show
InstallDir "$PROFILE\AviutlKoseki"

VIProductVersion "1.0.0.0"
VIAddVersionKey /LANG=1041 "ProductName" "Aviutl戸籍謄本"
VIAddVersionKey /LANG=1041 "FileDescription" "Aviutl戸籍謄本 セットアップ"
VIAddVersionKey /LANG=1041 "FileVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=1041 "ProductVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=1041 "LegalCopyright" "Copyright (C) 2026 SevenStarSide"

Var AviUtlPath
Var AviUtlDir
Var AviUtl2Path
Var AviUtl2Dir
Var PrimaryDir
Var DesktopShortcut
Var Dialog
Var PathText
Var Path2Text
Var BrowseButton
Var Browse2Button
Var ShortcutCheckbox
Var ExEditPath
Var InstallTargetDir
Var InstallTargetExe
Var Measure2Dir
Var Measure2Path

!define MUI_ICON "${ICON_PATH}"
!define MUI_UNICON "${ICON_PATH}"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$PrimaryDir\koseki.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Aviutl戸籍謄本を起動します"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${LICENSE_PATH}"
Page custom AviUtlPageCreate AviUtlPageLeave
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "Japanese"

Function .onInit
  SetShellVarContext current
  StrCpy $DesktopShortcut 1
  ReadRegStr $AviUtlPath HKCU "Software\AviutlKoseki" "AviUtlPath"
  ReadRegStr $AviUtl2Path HKCU "Software\AviutlKoseki" "AviUtl2Path"

  ClearErrors
  ${GetOptions} $CMDLINE "/AVIUTL=" $0
  ${IfNot} ${Errors}
    StrCpy $AviUtlPath $0
  ${EndIf}
  ClearErrors
  ${GetOptions} $CMDLINE "/AVIUTL2=" $0
  ${IfNot} ${Errors}
    StrCpy $AviUtl2Path $0
  ${EndIf}
  ClearErrors
  ${GetOptions} $CMDLINE "/DESKTOPSHORTCUT=" $0
  ${IfNot} ${Errors}
    StrCpy $DesktopShortcut $0
  ${EndIf}

  ${If} ${FileExists} "$DESKTOP\Aviutl戸籍謄本.lnk"
    StrCpy $DesktopShortcut 1
  ${Else}
    ReadRegStr $0 HKCU "Software\AviutlKoseki" "InstallDir"
    ${If} $0 != ""
      ; 更新時に、以前作らなかったショートカットを勝手に増やさない。
      ; ただし /DESKTOPSHORTCUT=1 が明示された場合はそれを優先する。
      ClearErrors
      ${GetOptions} $CMDLINE "/DESKTOPSHORTCUT=" $1
      ${If} ${Errors}
        StrCpy $DesktopShortcut 0
      ${EndIf}
    ${EndIf}
  ${EndIf}

  ${If} $AviUtlPath == ""
    ${If} ${FileExists} "$PROFILE\aviutl\aviutl.exe"
      StrCpy $AviUtlPath "$PROFILE\aviutl\aviutl.exe"
    ${ElseIf} ${FileExists} "C:\aviutl\aviutl.exe"
      StrCpy $AviUtlPath "C:\aviutl\aviutl.exe"
    ${ElseIf} ${FileExists} "$PROGRAMFILES\aviutl\aviutl.exe"
      StrCpy $AviUtlPath "$PROGRAMFILES\aviutl\aviutl.exe"
    ${ElseIf} ${FileExists} "$PROGRAMFILES64\aviutl\aviutl.exe"
      StrCpy $AviUtlPath "$PROGRAMFILES64\aviutl\aviutl.exe"
    ${EndIf}
  ${EndIf}
  ${If} $AviUtl2Path == ""
    ${If} ${FileExists} "$PROGRAMFILES64\AviUtl2\aviutl2.exe"
      StrCpy $AviUtl2Path "$PROGRAMFILES64\AviUtl2\aviutl2.exe"
    ${ElseIf} ${FileExists} "$PROFILE\aviutl2\aviutl2.exe"
      StrCpy $AviUtl2Path "$PROFILE\aviutl2\aviutl2.exe"
    ${ElseIf} ${FileExists} "C:\aviutl2\aviutl2.exe"
      StrCpy $AviUtl2Path "C:\aviutl2\aviutl2.exe"
    ${EndIf}
  ${EndIf}
FunctionEnd

Function BrowseAviUtl
  ${NSD_GetText} $PathText $0
  nsDialogs::SelectFileDialog open $0 "aviutl.exe|aviutl.exe|実行ファイル|*.exe|すべてのファイル|*.*"
  Pop $1
  ${If} $1 != ""
    ${NSD_SetText} $PathText $1
  ${EndIf}
FunctionEnd

Function BrowseAviUtl2
  ${NSD_GetText} $Path2Text $0
  nsDialogs::SelectFileDialog open $0 "aviutl2.exe|aviutl2.exe|実行ファイル|*.exe|すべてのファイル|*.*"
  Pop $1
  ${If} $1 != ""
    ${NSD_SetText} $Path2Text $1
  ${EndIf}
FunctionEnd

Function AviUtlPageCreate
  nsDialogs::Create 1018
  Pop $Dialog
  ${If} $Dialog == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0 0 100% 12u "aviutl.exe を選択してください。（任意）"
  Pop $0
  ${NSD_CreateText} 0 14u 78% 13u "$AviUtlPath"
  Pop $PathText
  ${NSD_CreateBrowseButton} 80% 14u 20% 13u "参照..."
  Pop $BrowseButton
  ${NSD_OnClick} $BrowseButton BrowseAviUtl

  ${NSD_CreateLabel} 0 34u 100% 12u "aviutl2.exe を選択してください。（任意）"
  Pop $0
  ${NSD_CreateText} 0 48u 78% 13u "$AviUtl2Path"
  Pop $Path2Text
  ${NSD_CreateBrowseButton} 80% 48u 20% 13u "参照..."
  Pop $Browse2Button
  ${NSD_OnClick} $Browse2Button BrowseAviUtl2

  ${NSD_CreateLabel} 0 68u 100% 52u "どちらか一方でも、両方でもかまいません。koseki.exe と設定ファイル koseki.json は、選択した実行ファイルと同じフォルダに作成されます。既に koseki.json がある場合は設定内容を上書きせず、koseki.exe のみを更新します。編集時間記録プラグインは、aviutl.exe 選択時に measure.auf が plugins フォルダへ、aviutl2.exe 選択時に measure.aux2 が AviUtl2 の Plugin フォルダへ追加されます。"
  Pop $0

  ${NSD_CreateCheckbox} 0 128u 100% 12u "デスクトップにショートカットを作成します"
  Pop $ShortcutCheckbox
  ${If} $DesktopShortcut == 1
    ${NSD_SetState} $ShortcutCheckbox ${BST_CHECKED}
  ${Else}
    ${NSD_SetState} $ShortcutCheckbox ${BST_UNCHECKED}
  ${EndIf}

  nsDialogs::Show
FunctionEnd

Function ValidatePaths
  StrCpy $AviUtlDir ""
  StrCpy $AviUtl2Dir ""
  ${If} $AviUtlPath != ""
    ${GetFileName} $AviUtlPath $0
    ${IfNot} ${FileExists} $AviUtlPath
      MessageBox MB_OK|MB_ICONEXCLAMATION "aviutl.exe が見つかりません。パスをご確認ください。"
      Abort
    ${EndIf}
    ${If} $0 != "aviutl.exe"
      MessageBox MB_OK|MB_ICONEXCLAMATION "aviutl.exe を選択してください。"
      Abort
    ${EndIf}
    ${GetParent} $AviUtlPath $AviUtlDir
  ${EndIf}
  ${If} $AviUtl2Path != ""
    ${GetFileName} $AviUtl2Path $0
    ${IfNot} ${FileExists} $AviUtl2Path
      MessageBox MB_OK|MB_ICONEXCLAMATION "aviutl2.exe が見つかりません。パスをご確認ください。"
      Abort
    ${EndIf}
    ${If} $0 != "aviutl2.exe"
      MessageBox MB_OK|MB_ICONEXCLAMATION "aviutl2.exe を選択してください。"
      Abort
    ${EndIf}
    ${GetParent} $AviUtl2Path $AviUtl2Dir
  ${EndIf}
  ${If} $AviUtlDir == ""
  ${AndIf} $AviUtl2Dir == ""
    MessageBox MB_OK|MB_ICONEXCLAMATION "aviutl.exe または aviutl2.exe のどちらかを選択してください。"
    Abort
  ${EndIf}
  ${If} $AviUtl2Dir != ""
    StrCpy $PrimaryDir $AviUtl2Dir
  ${Else}
    StrCpy $PrimaryDir $AviUtlDir
  ${EndIf}
FunctionEnd

Function CheckWritableDir
  Exch $0
  ClearErrors
  FileOpen $1 "$0\.koseki_setup_write_test" w
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONEXCLAMATION "$0 に書き込めません。フォルダの権限をご確認いただくか、セットアップを管理者として実行してください。"
    Abort
  ${EndIf}
  FileClose $1
  Delete "$0\.koseki_setup_write_test"
  Pop $0
FunctionEnd

Function CheckWritable
  ${If} $AviUtlDir != ""
    Push $AviUtlDir
    Call CheckWritableDir
  ${EndIf}
  ${If} $AviUtl2Dir != ""
    Push $AviUtl2Dir
    Call CheckWritableDir
  ${EndIf}
FunctionEnd

Function AviUtlPageLeave
  ${NSD_GetText} $PathText $AviUtlPath
  ${NSD_GetText} $Path2Text $AviUtl2Path
  ${NSD_GetState} $ShortcutCheckbox $DesktopShortcut
  Call ValidatePaths
  Call CheckWritable
FunctionEnd

Function JsonEscape
  Exch $0
  Push $1
  ${StrRep} $1 $0 "\" "\\"
  ${StrRep} $0 $1 '"' '\"'
  Pop $1
  Exch $0
FunctionEnd

; $InstallTargetDir / $InstallTargetExe へ koseki.exe と koseki.json を配置する
Function InstallToDir
  SetOutPath "$InstallTargetDir"
  SetOverwrite on
  File /oname=koseki.exe "${PAYLOAD_EXE}"
  DetailPrint "koseki.exe を $InstallTargetDir に配置しました。"

  ${If} ${FileExists} "$InstallTargetDir\koseki.json"
    DetailPrint "既存の設定ファイル koseki.json は上書きしません。"
  ${ElseIf} ${FileExists} "$PROFILE\.aviutl_hikkoshi.json"
    CopyFiles "$PROFILE\.aviutl_hikkoshi.json" "$InstallTargetDir\koseki.json"
    DetailPrint "以前の設定を koseki.json へ引き継ぎました。"
  ${Else}
    StrCpy $ExEditPath ""
    ${If} $AviUtlDir != ""
      ${If} ${FileExists} "$AviUtlDir\exedit.ini"
        StrCpy $ExEditPath "$AviUtlDir\exedit.ini"
      ${ElseIf} ${FileExists} "$AviUtlDir\plugins\exedit.ini"
        StrCpy $ExEditPath "$AviUtlDir\plugins\exedit.ini"
      ${EndIf}
    ${EndIf}

    Push $InstallTargetExe
    Call JsonEscape
    Pop $1
    Push $ExEditPath
    Call JsonEscape
    Pop $2
    Push "$PROFILE\Downloads"
    Call JsonEscape
    Pop $3
    Push "$PROFILE\Documents"
    Call JsonEscape
    Pop $4

    ClearErrors
    FileOpen $0 "$InstallTargetDir\koseki.json" w
    ${If} ${Errors}
      MessageBox MB_OK|MB_ICONEXCLAMATION "設定ファイル koseki.json を作成できませんでした。"
      Abort
    ${EndIf}
    ; UTF-16LE BOM + JSON。日本語を含むパスでも壊れないようにする。
    FileWriteByte $0 0xFF
    FileWriteByte $0 0xFE
    FileWriteUTF16LE $0 '{$\r$\n'
    FileWriteUTF16LE $0 '  "version": 2,$\r$\n'
    FileWriteUTF16LE $0 '  "aviutl_path": "$1",$\r$\n'
    FileWriteUTF16LE $0 '  "edit_folder": "",$\r$\n'
    FileWriteUTF16LE $0 '  "exedit_ini_path": "$2",$\r$\n'
    FileWriteUTF16LE $0 '  "dark": true,$\r$\n'
    FileWriteUTF16LE $0 '  "scan_target": "$3",$\r$\n'
    FileWriteUTF16LE $0 '  "scan_search": "$4"$\r$\n'
    FileWriteUTF16LE $0 '}$\r$\n'
    FileClose $0
    DetailPrint "設定ファイル koseki.json を作成しました。"
  ${EndIf}
FunctionEnd

Section "Aviutl戸籍謄本" SecMain
  SetShellVarContext current
  Call ValidatePaths
  Call CheckWritable

  ${If} $AviUtlDir != ""
    StrCpy $InstallTargetDir $AviUtlDir
    StrCpy $InstallTargetExe $AviUtlPath
    Call InstallToDir

    CreateDirectory "$AviUtlDir\plugins"
    SetOutPath "$AviUtlDir\plugins"
    SetOverwrite on
    File /oname=measure.auf "${MEASURE_AUF}"
    DetailPrint "measure.auf を $AviUtlDir\plugins に配置しました。"
    ; 本体と同じフォルダに古い measure.auf があると二重に読み込まれるため消す。
    Delete "$AviUtlDir\measure.auf"
  ${EndIf}

  StrCpy $Measure2Path ""
  ${If} $AviUtl2Dir != ""
    StrCpy $InstallTargetDir $AviUtl2Dir
    StrCpy $InstallTargetExe $AviUtl2Path
    Call InstallToDir

    ; AviUtl2 のプラグインはデータフォルダの Plugin 配下。
    ; exe の隣に data フォルダがあればそれがデータフォルダになる。
    ${If} ${FileExists} "$AviUtl2Dir\data\*.*"
      StrCpy $Measure2Dir "$AviUtl2Dir\data\Plugin"
    ${Else}
      ReadEnvStr $0 "ProgramData"
      ${If} $0 == ""
        StrCpy $0 "C:\ProgramData"
      ${EndIf}
      StrCpy $Measure2Dir "$0\aviutl2\Plugin"
    ${EndIf}
    CreateDirectory "$Measure2Dir"
    SetOutPath "$Measure2Dir"
    SetOverwrite on
    ClearErrors
    File /oname=measure.aux2 "${MEASURE_AUX2}"
    ${If} ${Errors}
      DetailPrint "measure.aux2 を $Measure2Dir に配置できませんでした。フォルダの権限をご確認ください。"
    ${Else}
      StrCpy $Measure2Path "$Measure2Dir\measure.aux2"
      DetailPrint "measure.aux2 を $Measure2Dir に配置しました。"
    ${EndIf}
  ${EndIf}

  CreateDirectory "$LOCALAPPDATA\AviutlKoseki"
  WriteUninstaller "$LOCALAPPDATA\AviutlKoseki\koseki_uninstall.exe"

  WriteRegStr HKCU "Software\AviutlKoseki" "AviUtlPath" "$AviUtlPath"
  WriteRegStr HKCU "Software\AviutlKoseki" "AviUtl2Path" "$AviUtl2Path"
  WriteRegStr HKCU "Software\AviutlKoseki" "AviUtlDir" "$AviUtlDir"
  WriteRegStr HKCU "Software\AviutlKoseki" "AviUtl2Dir" "$AviUtl2Dir"
  WriteRegStr HKCU "Software\AviutlKoseki" "InstallDir" "$PrimaryDir"
  WriteRegStr HKCU "Software\AviutlKoseki" "SettingsPath" "$PrimaryDir\koseki.json"
  ${If} $AviUtlDir != ""
    WriteRegStr HKCU "Software\AviutlKoseki" "MeasurePath" "$AviUtlDir\plugins\measure.auf"
  ${Else}
    WriteRegStr HKCU "Software\AviutlKoseki" "MeasurePath" ""
  ${EndIf}
  WriteRegStr HKCU "Software\AviutlKoseki" "Measure2Path" "$Measure2Path"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "DisplayName" "Aviutl戸籍謄本"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "InstallLocation" "$PrimaryDir"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "DisplayIcon" "$PrimaryDir\koseki.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "UninstallString" '"$LOCALAPPDATA\AviutlKoseki\koseki_uninstall.exe"'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki" "NoRepair" 1

  SetOutPath "$PrimaryDir"
  ${If} $DesktopShortcut == 1
    CreateShortCut "$DESKTOP\Aviutl戸籍謄本.lnk" "$PrimaryDir\koseki.exe" "" "$PrimaryDir\koseki.exe" 0 SW_SHOWNORMAL "" "AviUtlプロジェクトの依存関係を確認します"
    DetailPrint "デスクトップにショートカットを作成しました。"
  ${Else}
    Delete "$DESKTOP\Aviutl戸籍謄本.lnk"
    DetailPrint "デスクトップショートカットは作成しません。"
  ${EndIf}
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  Delete "$DESKTOP\Aviutl戸籍謄本.lnk"
  ReadRegStr $0 HKCU "Software\AviutlKoseki" "AviUtlDir"
  ReadRegStr $1 HKCU "Software\AviutlKoseki" "AviUtl2Dir"
  ReadRegStr $2 HKCU "Software\AviutlKoseki" "Measure2Path"
  ReadRegStr $3 HKCU "Software\AviutlKoseki" "InstallDir"
  ${If} $0 == ""
  ${AndIf} $1 == ""
    StrCpy $0 "$3"
  ${EndIf}
  ${If} $0 != ""
    Delete "$0\koseki.exe"
    Delete "$0\plugins\measure.auf"
    Delete "$0\measure.auf"
  ${EndIf}
  ${If} $1 != ""
    Delete "$1\koseki.exe"
  ${EndIf}
  ${If} $2 != ""
    Delete "$2"
  ${EndIf}
  DetailPrint "設定ファイル koseki.json は残しました。"
  Delete "$LOCALAPPDATA\AviutlKoseki\koseki_uninstall.exe"
  RMDir /r "$LOCALAPPDATA\AviutlKoseki"
  DeleteRegKey HKCU "Software\AviutlKoseki"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AviutlKoseki"
SectionEnd

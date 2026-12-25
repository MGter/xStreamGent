; xSgent Windows 安装包（NSIS 3，Unicode）
; 由 scripts/build-windows.ps1 调用：
;   makensis /DVERSION=<版本> /DVERSION4=<版本.0> packaging/windows/xsgent.nsi
; 按当前用户安装（不弹 UAC），默认装到 %LOCALAPPDATA%\Programs\xSgent；
; 卸载只删程序目录与快捷方式，不删用户数据 %USERPROFILE%\.xsgent。

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif
!ifndef VERSION4
  !define VERSION4 "0.0.0.0"
!endif

!define APP_NAME "xSgent"
!define APP_PUBLISHER "xStreamGent"
!define APP_EXE "xSgent.exe"
!define APP_DIR "xSgent"
!define APP_ID "xSgent.Desktop"
!define APP_URL "https://github.com/xStreamGent"

Name "${APP_NAME} ${VERSION}"
OutFile "..\..\dist\windows\xSgent-Setup-${VERSION}.exe"
InstallDir "$LOCALAPPDATA\Programs\${APP_NAME}"
InstallDirRegKey HKCU "Software\${APP_ID}" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUninstDetails show
BrandingText "${APP_NAME} ${VERSION}"

VIProductVersion "${VERSION4}"
VIAddVersionKey /LANG=2052 "ProductName" "${APP_NAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APP_NAME} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "CompanyName" "${APP_PUBLISHER}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "${APP_PUBLISHER}"

!define MUI_ICON "..\..\src\xsgent\desktop\assets\xsgent.ico"
!define MUI_UNICON "..\..\src\xsgent\desktop\assets\xsgent.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "立即启动 ${APP_NAME}（后台挂起本地服务，用浏览器打开界面）"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

LangString DESC_CORE ${LANG_SIMPCHINESE} "xSgent 桌面端：后台挂起本地 Web 服务 + 托盘图标，点击用系统浏览器打开界面。"
LangString DESC_DESKTOP ${LANG_SIMPCHINESE} "在桌面创建 xSgent 快捷方式。"
LangString DESC_AUTOSTART ${LANG_SIMPCHINESE} "登录 Windows 后自动在后台挂起服务并常驻托盘（不弹出界面）。"

Function .onInit
  ; 只支持 64 位 Windows（打包产物为 x64；ARM64 Windows 可通过 x64 仿真运行）
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "xSgent 仅支持 64 位 Windows。"
    Abort
  ${EndIf}

  ; 安装前提示：建议升级到 PowerShell 7（探测方式参考 codex：先找 PATH 里的 pwsh.exe，再看默认安装目录）
  SearchPath $0 "pwsh.exe"
  ${If} $0 == ""
    ${IfNot} ${FileExists} "$PROGRAMFILES64\PowerShell\7\pwsh.exe"
      MessageBox MB_OKCANCEL|MB_ICONINFORMATION "未检测到 PowerShell 7（pwsh.exe），当前系统可能只有 Windows PowerShell 5.1。$\r$\n建议先升级到 PowerShell 7，在终端执行：winget install --id Microsoft.PowerShell$\r$\n$\r$\n点击“确定”继续安装，点击“取消”退出安装。" /SD IDOK IDOK +2
      Abort
    ${EndIf}
  ${EndIf}
FunctionEnd

Section "xSgent 桌面端（必需）" SEC_CORE
  SectionIn RO
  ; 升级/重装前先结束正在运行的桌面端与后台服务（--serve 子进程也是 xSgent.exe）
  DetailPrint "停止正在运行的 ${APP_NAME}…"
  nsExec::ExecToLog 'taskkill /IM ${APP_EXE} /T /F'
  Pop $0

  SetOutPath "$INSTDIR"
  DetailPrint "复制程序文件…"
  File /r "..\..\dist\windows\${APP_DIR}\*.*"

  WriteUninstaller "$INSTDIR\uninstall.exe"

  ; 安装信息（当前用户，无需管理员）
  WriteRegStr HKCU "Software\${APP_ID}" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "DisplayIcon" "$INSTDIR\${APP_EXE}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "URLInfoAbout" "${APP_URL}"
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}" "NoRepair" 1

  ; 开始菜单
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk" "$INSTDIR\uninstall.exe"
SectionEnd

Section "桌面快捷方式" SEC_DESKTOP
  CreateShortCut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
SectionEnd

Section "开机自动启动（后台常驻托盘）" SEC_AUTOSTART
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}" '"$INSTDIR\${APP_EXE}" --minimized'
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_CORE} $(DESC_CORE)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_DESKTOP} $(DESC_DESKTOP)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_AUTOSTART} $(DESC_AUTOSTART)
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Function un.onInit
  ; 卸载前同样先结束程序
  nsExec::ExecToLog 'taskkill /IM ${APP_EXE} /T /F'
  Pop $0
FunctionEnd

Section "Uninstall"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"
  Delete "$DESKTOP\${APP_NAME}.lnk"

  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}"
  DeleteRegKey HKCU "Software\${APP_ID}"

  ; 只删程序目录；%USERPROFILE%\.xsgent 里的配置、会话和令牌保留
  RMDir /r "$INSTDIR"
SectionEnd

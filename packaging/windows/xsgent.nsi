; xSgent Windows 安装包（NSIS 3，Unicode）
; 由 scripts/build-windows.ps1 调用：
;   makensis /DVERSION=<版本> /DVERSION4=<版本.0> packaging/windows/xsgent.nsi
; 按当前用户安装（不弹 UAC），默认装到 %LOCALAPPDATA%\Programs\xSgent；
; 卸载只删程序目录与快捷方式，不删用户数据 %USERPROFILE%\.xsgent。

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"
!include "Sections.nsh"
!include "WinMessages.nsh"
!define MARKER ".xsgent-desktop-installed"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif
!ifndef VERSION4
  !define VERSION4 "0.0.0.0"
!endif

!define APP_NAME "xSgent"
!define APP_PUBLISHER "xStreamGent"
!define APP_EXE "xSgent.exe"
!define CLI_EXE "xsgent-cli.exe"
!define APP_DIR "xSgent"
!define APP_ID "xSgent.Desktop"
!define APP_URL "https://github.com/MGter/xStreamGent"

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
LangString DESC_AUTOSTART ${LANG_SIMPCHINESE} "登录 Windows 后自动在后台挂起服务并常驻托盘（不弹出界面）。默认不勾选，升级时保留已有设置。"
LangString DESC_PATH ${LANG_SIMPCHINESE} "将安装目录加入当前用户 PATH，安装后可在终端直接运行 xsgent-cli。"

; 目录页与静默安装共用校验。只接管空目录或本安装器标记过的目录。
Function CheckDirectory
  GetFullPathName $0 "$INSTDIR"
  StrCmp $0 "" invalid
  ${GetRoot} "$0" $1
  StrCmp $1 "" invalid
  StrCmp $0 "$1" invalid
  StrCmp $0 "$1\" invalid
  ReadEnvStr $1 USERPROFILE
  StrCmp $0 "$1" invalid
  StrCmp $0 "$1\.xsgent" invalid
  StrCmp $0 "$DESKTOP" invalid
  StrCmp $0 "$DOCUMENTS" invalid
  StrCmp $0 "$LOCALAPPDATA" invalid
  StrCmp $0 "$LOCALAPPDATA\Programs" invalid
  StrCmp $0 "$APPDATA" invalid
  StrCmp $0 "$PROGRAMFILES" invalid
  StrCmp $0 "$PROGRAMFILES64" invalid
  StrCmp $0 "$WINDIR" invalid
  StrCmp $0 "$SYSDIR" invalid
  StrCmp $0 "$TEMP" invalid
  IfFileExists "$0\${MARKER}\*.*" invalid
  IfFileExists "$0\${MARKER}" valid
  ; 兼容 0.5.1 及更早版本安装的目录：当时还没有安装标记，但具备完整旧版安装结构
  IfFileExists "$0\${APP_EXE}\*.*" not_legacy
  ${If} ${FileExists} "$0\${APP_EXE}"
  ${AndIf} ${FileExists} "$0\uninstall.exe"
  ${AndIf} ${FileExists} "$0\_internal\*.*"
    Goto valid
  ${EndIf}
  not_legacy:
  IfFileExists "$0\*.*" 0 valid
  ClearErrors
  FindFirst $1 $2 "$0\*.*"
  StrCmp $1 "" invalid
  scan:
    StrCmp $2 "." next
    StrCmp $2 ".." next
    FindClose $1
    Goto invalid
  next:
    FindNext $1 $2
    IfErrors 0 scan
    FindClose $1
  valid:
    ClearErrors
    Return
  invalid:
    SetErrors
FunctionEnd

Function .onVerifyInstDir
  Call CheckDirectory
  IfErrors 0 +2
    Abort
FunctionEnd

; 用同一内核句柄核对完整路径并终止，避免 PID 复用或同名程序误杀。
; 目标映像为当前安装目录与注册表记录的旧安装目录下的 xSgent.exe 与 xsgent-cli.exe
; （覆盖安装/换目录安装）；桌面壳、服务、helper 与 CLI 共用 _internal 运行库。
; 发现正在运行的进程时先询问用户：确定→结束进程并等待退出；取消→中止本次安装/卸载。
; 静默安装（/S）由 /SD IDOK 自动确认。无法访问的进程交给文件占用检查兜底。
!macro PrepareUpdate ACTION
  DetailPrint "检查正在运行的 ${APP_NAME}…"
  GetFullPathName $7 "$INSTDIR"
  ${DoWhile} $7 != ""
    StrCpy $9 $7 1 -1
    ${If} $9 != "\"
      ${ExitDo}
    ${EndIf}
    StrCpy $7 $7 -1
  ${Loop}
  StrCpy $R2 "$7\${APP_EXE}"
  StrCpy $R3 "$7\${CLI_EXE}"

  StrCpy $R4 ""
  StrCpy $R5 ""
  ClearErrors
  ReadRegStr $8 HKCU "Software\${APP_ID}" "InstallDir"
  ClearErrors
  ${If} $8 != ""
    GetFullPathName $8 "$8"
    ${DoWhile} $8 != ""
      StrCpy $9 $8 1 -1
      ${If} $9 != "\"
        ${ExitDo}
      ${EndIf}
      StrCpy $8 $8 -1
    ${Loop}
    ${If} $8 != ""
      System::Call 'kernel32::CompareStringOrdinal(w r7, i -1, w r8, i -1, i 1) i.r6'
      ${If} $6 != 2
        StrCpy $R4 "$8\${APP_EXE}"
        StrCpy $R5 "$8\${CLI_EXE}"
      ${EndIf}
    ${EndIf}
  ${EndIf}

  StrCpy $R0 0
  retry:
    StrCpy $R1 0
    System::Alloc 65536
    Pop $0
    StrCmp $0 0 busy
    System::Call 'psapi::EnumProcesses(p r0, i 65536, *i .r1) i.r2'
    StrCmp $2 0 failed
    StrCmp $1 65536 failed
    loop:
      IntOp $1 $1 - 4
      IntCmp $1 0 inspect done inspect
    inspect:
      IntOp $2 $0 + $1
      System::Call '*$2(i .r3)'
      ; 0x101001 = SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
      System::Call 'kernel32::OpenProcess(i 0x101001, i 0, i r3) p.r4'
      StrCmp $4 0 loop
      System::Call 'kernel32::QueryFullProcessImageNameW(p r4, i 0, w .r5, *i ${NSIS_MAX_STRLEN}) i.r6'
      StrCmp $6 0 close
      System::Call 'kernel32::CompareStringOrdinal(w r5, i -1, w r12, i -1, i 1) i.r6'
      StrCmp $6 2 found
      System::Call 'kernel32::CompareStringOrdinal(w r5, i -1, w r13, i -1, i 1) i.r6'
      StrCmp $6 2 found
      StrCmp $R4 "" close
      System::Call 'kernel32::CompareStringOrdinal(w r5, i -1, w r14, i -1, i 1) i.r6'
      StrCmp $6 2 found
      System::Call 'kernel32::CompareStringOrdinal(w r5, i -1, w r15, i -1, i 1) i.r6'
      StrCmp $6 2 found
      Goto close
    found:
      StrCmp $R0 1 kill ask
    ask:
      MessageBox MB_OKCANCEL|MB_ICONQUESTION "检测到 ${APP_NAME} 正在运行（桌面端、后台服务或命令行）。$\r$\n${ACTION}前需要先关闭它，是否立即结束这些进程？$\r$\n$\r$\n点击“确定”：立即结束进程并继续${ACTION}$\r$\n点击“取消”：不结束进程，取消${ACTION}" /SD IDOK IDOK confirm IDCANCEL cancel
    cancel:
      System::Call 'kernel32::CloseHandle(p r4)'
      System::Free $0
      Abort "已取消${ACTION}：${APP_NAME} 仍在运行，请先手动退出后重试。"
    confirm:
      StrCpy $R0 1
    kill:
      System::Call 'kernel32::TerminateProcess(p r4, i 1) i.r6'
      StrCmp $6 0 close
      System::Call 'kernel32::WaitForSingleObject(p r4, i 5000)'
      IntOp $R1 $R1 + 1
    close:
      System::Call 'kernel32::CloseHandle(p r4)'
      Goto loop
    failed:
      System::Free $0
      Goto busy
    done:
      System::Free $0
      StrCmp $R1 0 +2
        DetailPrint "已结束 $R1 个运行中的 ${APP_NAME} 进程"
      StrCpy $1 20
    wait:
      IfFileExists "$R2" 0 wait_cli_init
      System::Call 'kernel32::CreateFileW(w r12, i 0x40000000, i 0, p 0, i 3, i 0, p 0) p.r2'
      StrCmp $2 -1 0 unlocked
      Sleep 250
      IntOp $1 $1 - 1
      StrCmp $1 0 busy wait
    unlocked:
      System::Call 'kernel32::CloseHandle(p r2)'
    wait_cli_init:
      StrCpy $1 20
    wait_cli:
      IfFileExists "$R3" 0 cleanup
      System::Call 'kernel32::CreateFileW(w r13, i 0x40000000, i 0, p 0, i 3, i 0, p 0) p.r2'
      StrCmp $2 -1 0 unlocked_cli
      Sleep 250
      IntOp $1 $1 - 1
      StrCmp $1 0 busy wait_cli
    unlocked_cli:
      System::Call 'kernel32::CloseHandle(p r2)'
    cleanup:
      ClearErrors
      IfFileExists "$INSTDIR\_internal\*.*" 0 ready
      RMDir /r "$INSTDIR\_internal"
      IfErrors busy ready
    busy:
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "无法更新程序文件，请关闭 ${APP_NAME}（含命令行）并检查目录权限后重试。" /SD IDCANCEL IDRETRY retry
      Abort
    ready:
!macroend

Section "xSgent 桌面端（必需）" SEC_CORE
  SectionIn RO
  Call CheckDirectory
  IfErrors 0 +2
    Abort "请选择空目录或带安装标记的 xSgent 目录。"
  !insertmacro PrepareUpdate "安装"

  SetOutPath "$INSTDIR"
  ClearErrors
  FileOpen $0 "$INSTDIR\${MARKER}" w
  IfErrors 0 +2
    Abort "无法创建安装标记。"
  FileClose $0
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

Section "将命令行加入用户 PATH（xsgent-cli）" SEC_PATH
  ClearErrors
  ReadRegStr $0 HKCU "Environment" "Path"
  ClearErrors
  ${If} $0 == ""
    WriteRegExpandStr HKCU "Environment" "Path" "$INSTDIR"
    SendMessage ${HWND_BROADCAST} ${WM_SETTINGCHANGE} 0 "STR:Environment" /TIMEOUT=5000
  ${Else}
    ; 避免重复追加：检查 ;$0; 中是否已包含 ;$INSTDIR;
    StrCpy $1 ";$0;"
    StrCpy $2 ";$INSTDIR;"
    System::Call 'shlwapi::StrStrIW(w r1, w r2) p.r3'
    ${If} $3 == 0
      WriteRegExpandStr HKCU "Environment" "Path" "$0;$INSTDIR"
      SendMessage ${HWND_BROADCAST} ${WM_SETTINGCHANGE} 0 "STR:Environment" /TIMEOUT=5000
    ${EndIf}
  ${EndIf}
SectionEnd

; /o：新装默认不勾选；升级时由 .onInit 保留已有的开机自启选项
Section /o "开机自动启动（后台常驻托盘）" SEC_AUTOSTART
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}" '"$INSTDIR\${APP_EXE}" --minimized'
SectionEnd

; 放在 SEC_AUTOSTART 定义之后，以便引用 ${SEC_AUTOSTART} 保留老用户已有自启设置
Function .onInit
  ; 只支持 64 位 Windows（打包产物为 x64；ARM64 Windows 可通过 x64 仿真运行）
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "xSgent 仅支持 64 位 Windows。"
    Abort
  ${EndIf}

  ; 升级时若已有开机自启注册表项，默认保持勾选，避免静默移除
  ClearErrors
  ReadRegStr $0 HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}"
  ClearErrors
  ${If} $0 != ""
    !insertmacro SelectSection ${SEC_AUTOSTART}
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

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_CORE} $(DESC_CORE)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_DESKTOP} $(DESC_DESKTOP)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_PATH} $(DESC_PATH)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_AUTOSTART} $(DESC_AUTOSTART)
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Section -Finalize
  SectionGetFlags ${SEC_AUTOSTART} $0
  IntOp $0 $0 & ${SF_SELECTED}
  ${If} $0 == 0
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}"
  ${EndIf}
SectionEnd

Section "Uninstall"
  IfFileExists "$INSTDIR\${MARKER}\*.*" invalidMarker
  IfFileExists "$INSTDIR\${MARKER}" +2
  invalidMarker:
    Abort "缺少有效安装标记，已停止卸载。"
  !insertmacro PrepareUpdate "卸载"
  Delete "$INSTDIR\${APP_EXE}"
  Delete "$INSTDIR\${CLI_EXE}"
  Delete "$INSTDIR\uninstall.exe"
  IfErrors 0 +2
    Abort "无法删除程序文件，请关闭程序后重新卸载。"
  Delete "$INSTDIR\${MARKER}"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"
  Delete "$DESKTOP\${APP_NAME}.lnk"

  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_NAME}"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_ID}"
  DeleteRegKey HKCU "Software\${APP_ID}"

  ; 从当前用户 PATH 中清理本安装目录（若曾写入）
  ClearErrors
  ReadRegStr $0 HKCU "Environment" "Path"
  ClearErrors
  ${If} $0 != ""
    StrCpy $1 ";$0;"
    StrCpy $2 ";$INSTDIR;"
    System::Call 'shlwapi::StrStrIW(w r1, w r2) p.r3'
    ${If} $3 != 0
      System::Call 'kernel32::SetEnvironmentVariableW(w "XSGENT_UNINST_DIR", w "$INSTDIR")'
      nsExec::ExecToLog "powershell.exe -NoLogo -NoProfile -NonInteractive -Command $\"$$t = $$env:XSGENT_UNINST_DIR; $$cur = [Environment]::GetEnvironmentVariable('Path', 'User'); if ($$cur) { $$kept = ($$cur -split ';') | Where-Object { $$_ -and ($$_.TrimEnd('\') -ine $$t.TrimEnd('\')) }; [Environment]::SetEnvironmentVariable('Path', ($$kept -join ';'), 'User') }$\""
      SendMessage ${HWND_BROADCAST} ${WM_SETTINGCHANGE} 0 "STR:Environment" /TIMEOUT=5000
    ${EndIf}
  ${EndIf}

  ; 仅移除空目录，保留用户自行添加的文件。
  RMDir "$INSTDIR"
SectionEnd

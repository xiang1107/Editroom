Unicode true
RequestExecutionLevel user
SetCompressor /SOLID lzma

!include "x64.nsh"
!define UninstallKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\Editroom"

Name "Editroom"
OutFile "${INSTALLER_OUT}"
InstallDir "$LOCALAPPDATA\Programs\Editroom"
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Function .onInit
    ${IfNot} ${RunningX64}
        MessageBox MB_ICONSTOP "Editroom requires 64-bit Windows." /SD IDOK
        Abort
    ${EndIf}
    StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Editroom"
FunctionEnd

Section "Install Editroom"
    SetShellVarContext current
    SetRegView 64
    ReadRegStr $0 HKCU "${UninstallKey}" "InstallLocation"
    ${If} $0 == $INSTDIR
    ${AndIf} ${FileExists} "$INSTDIR\Uninstall.exe"
        ClearErrors
        ExecWait '"$INSTDIR\Uninstall.exe" /S _?=$INSTDIR' $1
        ${If} ${Errors}
        ${OrIf} $1 != 0
            Abort "Close Editroom and retry the installation."
        ${EndIf}
        Delete "$INSTDIR\Uninstall.exe"
    ${EndIf}

    SetOutPath "$INSTDIR"
    ClearErrors
    File /r /x "uninstall-files.nsh" "*"
    ${If} ${Errors}
        Abort "Could not copy Editroom's files. Check that the installation folder is writable."
    ${EndIf}
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    CreateShortCut "$SMPROGRAMS\Editroom.lnk" "$INSTDIR\bin\Editroom.exe"
    WriteRegStr HKCU "${UninstallKey}" "DisplayName" "Editroom"
    WriteRegStr HKCU "${UninstallKey}" "DisplayIcon" "$INSTDIR\bin\Editroom.exe"
    WriteRegStr HKCU "${UninstallKey}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${UninstallKey}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    WriteRegDWORD HKCU "${UninstallKey}" "NoModify" 1
    WriteRegDWORD HKCU "${UninstallKey}" "NoRepair" 1
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    SetRegView 64
    SetOutPath "$TEMP"
    ClearErrors
    Delete "$INSTDIR\bin\Editroom.exe"
    ${If} ${Errors}
        Abort "Close Editroom and retry the uninstallation."
    ${EndIf}
    !include "uninstall-files.nsh"
    Delete "$SMPROGRAMS\Editroom.lnk"
    DeleteRegKey HKCU "${UninstallKey}"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
SectionEnd

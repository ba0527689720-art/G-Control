; Inno Setup 6 Script for Gemini Control v2.0.2
; Builds Setup_GeminiControl.exe with WebView2 wizard UI (Steps 1-2) and seamless handoff to Steps 3-4.

#define MyAppName "Gemini Control"
#define MyAppVersion "2.0.2"
#define MyAppPublisher "Gemini Control"
#define MyAppURL "https://github.com/ba0527689720-art/G-Control"
#define MyAppExeName "GeminiControl.exe"

[Setup]
AppId={{8F9B3A21-4E5D-4C6B-9A12-3D4E5F6A7B8C}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/releases
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\GeminiControl
DefaultGroupName={#MyAppName}
DisableWelcomePage=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
PrivilegesRequired=lowest
OutputDir=dist_installer
OutputBaseFilename=Setup_GeminiControl
SetupIconFile=robot_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
ChangesAssociations=yes
UninstallDisplayName={#MyAppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
WizardResizable=no
CloseApplications=yes
CloseApplicationsFilter=GeminiControl.exe
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "hebrew"; MessagesFile: "compiler:Languages\Hebrew.isl"

[Tasks]
Name: "desktopicon"; Description: "קיצור דרך בשולחן העבודה"; Flags: checkedonce
Name: "autostart"; Description: "הפעלה אוטומטית עם עליית Windows"; Flags: checkedonce
Name: "minimizetray"; Description: "מזעור למגש המערכת בעת סגירה או מזעור"; Flags: checkedonce

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\webview_profile"
Type: filesandordirs; Name: "{app}\webview_profiles"
Type: files; Name: "{app}\GeminiControl.exe"
Type: files; Name: "{app}\accounts.json"
Type: files; Name: "{app}\cloud_auth.json"
Type: files; Name: "{app}\config.json"
Type: files; Name: "{app}\tokens.json"
Type: files; Name: "{app}\triggers.json"

[Files]
Source: "installer_assets\SetupWizardUI.exe"; Flags: dontcopy
Source: "installer_assets\installer_ui.html"; Flags: dontcopy
Source: "installer_assets\Microsoft.Web.WebView2.Core.dll"; Flags: dontcopy
Source: "installer_assets\Microsoft.Web.WebView2.WinForms.dll"; Flags: dontcopy
Source: "installer_assets\WebView2Loader.dll"; Flags: dontcopy
Source: "robot_icon.ico"; Flags: dontcopy
Source: "dist\GeminiControl\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "robot_icon.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "POLICY.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--port 9988"; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--port 9988"; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "GeminiControl"; ValueData: """{app}\{#MyAppExeName}"" --port 9988"; Flags: uninsdeletevalue; Tasks: autostart; Check: not IsGcUpdateMode

[Code]
var
  GcUseWebUI: Boolean;
  GcIpcDir: string;
  GcTaskDesktop: Boolean;
  GcTaskAutoStart: Boolean;
  GcTaskTray: Boolean;
  GcLastProgressTick: Cardinal;
  GcLastPct: Integer;
  GcCancelPosted: Boolean;

  GcHeaderPanel: TPanel;
  GcHeaderDivider: TPanel;
  GcTitleLabel: TNewStaticText;
  GcSubLabel: TNewStaticText;
  GcStepTextLbl: array[1..4] of TNewStaticText;
  GcStepLine: array[1..4] of TPanel;
  GcTasksCard: TPanel;
  GcTasksCaption: TNewStaticText;
  GcInstallCard: TPanel;
  GcInstallTitle: TNewStaticText;

function PostMessageW(hWnd: HWND; Msg: Cardinal; wParam, lParam: LongInt): BOOL;
  external 'PostMessageW@user32.dll stdcall';

function GetTickCount(): Cardinal;
  external 'GetTickCount@kernel32.dll stdcall';

function HasWebView2InRoot(RootKey: Integer; SubKey: string): Boolean;
var
  Ver: string;
begin
  Result := False;
  if RegQueryStringValue(RootKey, SubKey, 'pv', Ver) then
  begin
    Ver := Trim(Ver);
    if (Ver <> '') and (Ver <> '0.0.0.0') then
      Result := True;
  end;
end;

function HasWebView2Runtime(): Boolean;
var
  Key64: string;
  Key32: string;
begin
  Key64 := 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Key32 := 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Result :=
    HasWebView2InRoot(HKLM, Key64) or
    HasWebView2InRoot(HKLM, Key32) or
    HasWebView2InRoot(HKCU, Key64) or
    HasWebView2InRoot(HKCU, Key32);
end;

procedure LoadStep1Tasks(FilePath: string);
var
  Lines: TArrayOfString;
  I: Integer;
  L: string;
begin
  GcTaskDesktop := True;
  GcTaskAutoStart := True;
  GcTaskTray := True;
  if LoadStringsFromFile(FilePath, Lines) then
  begin
    for I := 0 to GetArrayLength(Lines) - 1 do
    begin
      L := Trim(Lines[I]);
      if L = 'desktopicon=0' then GcTaskDesktop := False
      else if L = 'desktopicon=1' then GcTaskDesktop := True
      else if L = 'autostart=0' then GcTaskAutoStart := False
      else if L = 'autostart=1' then GcTaskAutoStart := True
      else if L = 'minimizetray=0' then GcTaskTray := False
      else if L = 'minimizetray=1' then GcTaskTray := True;
    end;
  end;
end;

procedure LoadWebUiBounds(FilePath: string; var X, Y, W, H: Integer);
var
  Lines: TArrayOfString;
  I: Integer;
  L: string;
begin
  X := -1;
  Y := -1;
  W := 660;
  H := 540;
  if LoadStringsFromFile(FilePath, Lines) then
  begin
    for I := 0 to GetArrayLength(Lines) - 1 do
    begin
      L := Trim(Lines[I]);
      if Pos('x=', L) = 1 then X := StrToIntDef(Copy(L, 3, Length(L)), X)
      else if Pos('y=', L) = 1 then Y := StrToIntDef(Copy(L, 3, Length(L)), Y)
      else if Pos('w=', L) = 1 then W := StrToIntDef(Copy(L, 3, Length(L)), W)
      else if Pos('h=', L) = 1 then H := StrToIntDef(Copy(L, 3, Length(L)), H);
    end;
  end;
end;

function IsGcUpdateMode(): Boolean;
var
  CmdTail: string;
  CfgPath: string;
  CfgAnsi: AnsiString;
  CfgText: string;
begin
  Result := False;
  CmdTail := UpperCase(GetCmdTail());
  if (Pos('/GCUPDATE', CmdTail) > 0) or (Pos('/UPDATE', CmdTail) > 0) then
  begin
    Result := True;
    Exit;
  end;
  CfgPath := ExpandConstant('{localappdata}\GeminiControl\config.json');
  if FileExists(CfgPath) then
  begin
    if LoadStringFromFile(CfgPath, CfgAnsi) then
    begin
      CfgText := LowerCase(String(CfgAnsi));
      if (Pos('"onboarding_completed": true', CfgText) > 0) or (Pos('"onboarding_completed":true', CfgText) > 0) then
      begin
        Result := True;
        Exit;
      end;
    end;
  end;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if IsGcUpdateMode() and (PageID = wpSelectTasks) then
    Result := True;
end;

function InitializeSetup(): Boolean;
var
  ErrCode: Integer;
  Res: Integer;
  WaitTicks: Integer;
begin
  Result := True;
  GcUseWebUI := False;
  GcTaskDesktop := True;
  GcTaskAutoStart := True;
  GcTaskTray := True;
  GcLastProgressTick := 0;
  GcLastPct := -1;
  GcCancelPosted := False;

  if not HasWebView2Runtime() then
  begin
    Res := MsgBox(
      'מערכת Gemini Control דורשת רכיב Microsoft Edge WebView2 Runtime שאינו מותקן כרגע במחשב.' + #13#10 +
      'לחיצה על "כן" תפתח את דף ההורדה הרשמי של מיקרוסופט (מומלץ להתקין לפני ההפעלה).' + #13#10 +
      'האם לפתוח את דף ההורדה כעת ולהמשיך בהתקנה?',
      mbConfirmation, MB_YESNOCANCEL);
    if Res = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
    if Res = IDYES then
    begin
      ShellExec('open', 'https://go.microsoft.com/fwlink/p/?LinkId=2124703', '', '', SW_SHOWNORMAL, ewNoWait, ErrCode);
    end;
    Exit;
  end;

  if not WizardSilent() then
  begin
    GcIpcDir := ExpandConstant('{tmp}');
    ExtractTemporaryFile('SetupWizardUI.exe');
    ExtractTemporaryFile('installer_ui.html');
    ExtractTemporaryFile('Microsoft.Web.WebView2.Core.dll');
    ExtractTemporaryFile('Microsoft.Web.WebView2.WinForms.dll');
    ExtractTemporaryFile('WebView2Loader.dll');
    ExtractTemporaryFile('robot_icon.ico');

    if IsGcUpdateMode() then
    begin
      Exec('taskkill.exe', '/F /IM GeminiControl.exe', '', SW_HIDE, ewWaitUntilTerminated, ErrCode);
      if Exec(GcIpcDir + '\SetupWizardUI.exe', '--ipc=' + AddQuotes(GcIpcDir) + ' --update', GcIpcDir, SW_SHOWNORMAL, ewNoWait, ErrCode) then
      begin
        WaitTicks := 0;
        while (WaitTicks < 240) and (not FileExists(GcIpcDir + '\ready.flag')) and (not FileExists(GcIpcDir + '\cancel.flag')) and (not FileExists(GcIpcDir + '\error.flag')) do
        begin
          Sleep(50);
          WaitTicks := WaitTicks + 1;
        end;

        if FileExists(GcIpcDir + '\cancel.flag') then
        begin
          Result := False;
          Exit;
        end;

        if FileExists(GcIpcDir + '\ready.flag') and (not FileExists(GcIpcDir + '\error.flag')) then
        begin
          GcUseWebUI := True;
        end
        else
        begin
          Log('SetupWizardUI (--update) fallback to native Inno UI.');
        end;
      end;
    end
    else if Exec(GcIpcDir + '\SetupWizardUI.exe', '--ipc=' + AddQuotes(GcIpcDir), GcIpcDir, SW_SHOWNORMAL, ewNoWait, ErrCode) then
    begin
      WaitTicks := 0;
      while (WaitTicks < 300) and (not FileExists(GcIpcDir + '\ready.flag')) and (not FileExists(GcIpcDir + '\cancel.flag')) and (not FileExists(GcIpcDir + '\error.flag')) do
      begin
        Sleep(50);
        WaitTicks := WaitTicks + 1;
      end;

      if FileExists(GcIpcDir + '\error.flag') then
      begin
        Log('SetupWizardUI error.flag detected during startup; falling back to native Inno UI.');
        Exit;
      end;

      if FileExists(GcIpcDir + '\cancel.flag') then
      begin
        Result := False;
        Exit;
      end;

      if FileExists(GcIpcDir + '\ready.flag') then
      begin
        while (not FileExists(GcIpcDir + '\step1.txt')) and (not FileExists(GcIpcDir + '\cancel.flag')) and (not FileExists(GcIpcDir + '\error.flag')) do
        begin
          Sleep(50);
        end;

        if FileExists(GcIpcDir + '\error.flag') then
        begin
          Log('SetupWizardUI error.flag detected during Step 1; falling back to native Inno UI.');
          Exit;
        end;

        if FileExists(GcIpcDir + '\cancel.flag') then
        begin
          Result := False;
          Exit;
        end;

        if FileExists(GcIpcDir + '\step1.txt') then
        begin
          GcUseWebUI := True;
          LoadStep1Tasks(GcIpcDir + '\step1.txt');
        end;
      end
      else
      begin
        Log('SetupWizardUI ready.flag timeout after 15s; falling back to native Inno UI.');
      end;
    end;
  end;
end;

function BoolToJson(B: Boolean): string;
begin
  if B then Result := 'true' else Result := 'false';
end;

procedure UpdateGcStepBar(ActiveStep: Integer);
var
  I: Integer;
  Titles: array[1..4] of string;
begin
  Titles[1] := '1. הגדרות התקנה';
  Titles[2] := '2. התקנת קבצים';
  Titles[3] := '3. גוגל ופרויקט';
  Titles[4] := '4. סיום';

  for I := 1 to 4 do
  begin
    if GcStepTextLbl[I] = nil then Exit;
    if I < ActiveStep then
    begin
      GcStepTextLbl[I].Caption := '✓ ' + Copy(Titles[I], 4, Length(Titles[I]));
      GcStepTextLbl[I].Font.Color := StrToColor('#16A34A');
      GcStepTextLbl[I].Font.Style := [fsBold];
      GcStepLine[I].Color := StrToColor('#E4E4E7');
      GcStepLine[I].Height := 1;
    end
    else if I = ActiveStep then
    begin
      GcStepTextLbl[I].Caption := Titles[I];
      GcStepTextLbl[I].Font.Color := StrToColor('#18181B');
      GcStepTextLbl[I].Font.Style := [fsBold];
      GcStepLine[I].Color := StrToColor('#18181B');
      GcStepLine[I].Height := 2;
    end
    else
    begin
      GcStepTextLbl[I].Caption := Titles[I];
      GcStepTextLbl[I].Font.Color := StrToColor('#71717A');
      GcStepTextLbl[I].Font.Style := [];
      GcStepLine[I].Color := StrToColor('#E4E4E7');
      GcStepLine[I].Height := 1;
    end;
  end;
end;

procedure InitializeWizard();
var
  OldW, OldH: Integer;
  I, MarginX, ColW, ColIdx, ColLeft: Integer;
begin
  if GcUseWebUI then
  begin
    WizardForm.BorderStyle := bsNone;
    WizardForm.Width := 0;
    WizardForm.Height := 0;
    WizardForm.Left := -32000;
    WizardForm.Top := -32000;
    if (not IsGcUpdateMode()) and (WizardForm.TasksList.Items.Count >= 3) then
    begin
      WizardForm.TasksList.Checked[0] := GcTaskDesktop;
      WizardForm.TasksList.Checked[1] := GcTaskAutoStart;
      WizardForm.TasksList.Checked[2] := GcTaskTray;
    end;
    Exit;
  end;

  OldW := WizardForm.Width;
  OldH := WizardForm.Height;
  WizardForm.Width := ScaleX(660);
  WizardForm.Height := ScaleY(540);
  WizardForm.Left := WizardForm.Left + (OldW - WizardForm.Width) div 2;
  WizardForm.Top := WizardForm.Top + (OldH - WizardForm.Height) div 2;

  WizardForm.Color := StrToColor('#FFFFFF');
  WizardForm.Font.Name := 'Segoe UI';
  WizardForm.MainPanel.Visible := False;
  WizardForm.Bevel1.Visible := False;
  WizardForm.PageNameLabel.Visible := False;
  WizardForm.PageDescriptionLabel.Visible := False;
  WizardForm.WizardSmallBitmapImage.Visible := False;
  WizardForm.SelectTasksLabel.Visible := False;

  MarginX := ScaleX(24);
  GcHeaderPanel := TPanel.Create(WizardForm);
  GcHeaderPanel.Parent := WizardForm;
  GcHeaderPanel.Left := 0;
  GcHeaderPanel.Top := 0;
  GcHeaderPanel.Width := WizardForm.ClientWidth;
  GcHeaderPanel.Height := ScaleY(120);
  GcHeaderPanel.BevelOuter := bvNone;
  GcHeaderPanel.ParentBackground := False;
  GcHeaderPanel.StyleElements := [];
  GcHeaderPanel.Color := StrToColor('#FFFFFF');

  ColW := (WizardForm.ClientWidth - (MarginX * 2)) div 4;
  for I := 1 to 4 do
  begin
    ColIdx := 4 - I;
    ColLeft := MarginX + (ColIdx * ColW);

    GcStepTextLbl[I] := TNewStaticText.Create(GcHeaderPanel);
    GcStepTextLbl[I].Parent := GcHeaderPanel;
    GcStepTextLbl[I].AutoSize := False;
    GcStepTextLbl[I].Alignment := taCenter;
    GcStepTextLbl[I].Left := ColLeft;
    GcStepTextLbl[I].Top := ScaleY(16);
    GcStepTextLbl[I].Width := ColW;
    GcStepTextLbl[I].Height := ScaleY(22);
    GcStepTextLbl[I].Font.Name := 'Segoe UI';
    GcStepTextLbl[I].Font.Size := 9;
    GcStepTextLbl[I].StyleElements := [];

    GcStepLine[I] := TPanel.Create(GcHeaderPanel);
    GcStepLine[I].Parent := GcHeaderPanel;
    GcStepLine[I].Left := ColLeft;
    GcStepLine[I].Top := ScaleY(42);
    GcStepLine[I].Width := ColW;
    GcStepLine[I].Height := 1;
    GcStepLine[I].BevelOuter := bvNone;
    GcStepLine[I].ParentBackground := False;
    GcStepLine[I].StyleElements := [];
    GcStepLine[I].Color := StrToColor('#E4E4E7');
  end;

  GcTitleLabel := TNewStaticText.Create(GcHeaderPanel);
  GcTitleLabel.Parent := GcHeaderPanel;
  GcTitleLabel.AutoSize := False;
  GcTitleLabel.Alignment := taRightJustify;
  GcTitleLabel.Left := MarginX;
  GcTitleLabel.Top := ScaleY(56);
  GcTitleLabel.Width := WizardForm.ClientWidth - (MarginX * 2);
  GcTitleLabel.Height := ScaleY(28);
  GcTitleLabel.Font.Name := 'Segoe UI';
  GcTitleLabel.Font.Size := 15;
  GcTitleLabel.Font.Style := [fsBold];
  GcTitleLabel.Font.Color := StrToColor('#18181B');
  GcTitleLabel.StyleElements := [];
  GcTitleLabel.Caption := 'ברוכים הבאים ל-Gemini Control';

  GcSubLabel := TNewStaticText.Create(GcHeaderPanel);
  GcSubLabel.Parent := GcHeaderPanel;
  GcSubLabel.AutoSize := False;
  GcSubLabel.Alignment := taRightJustify;
  GcSubLabel.Left := MarginX;
  GcSubLabel.Top := ScaleY(86);
  GcSubLabel.Width := WizardForm.ClientWidth - (MarginX * 2);
  GcSubLabel.Height := ScaleY(20);
  GcSubLabel.Font.Name := 'Segoe UI';
  GcSubLabel.Font.Size := 9;
  GcSubLabel.Font.Color := StrToColor('#52525B');
  GcSubLabel.StyleElements := [];
  GcSubLabel.Caption := 'שלב 1 מתוך 4 — בחר את העדפות ההתקנה וההפעלה במחשב';

  GcHeaderDivider := TPanel.Create(GcHeaderPanel);
  GcHeaderDivider.Parent := GcHeaderPanel;
  GcHeaderDivider.Left := MarginX;
  GcHeaderDivider.Top := ScaleY(115);
  GcHeaderDivider.Width := WizardForm.ClientWidth - (MarginX * 2);
  GcHeaderDivider.Height := 1;
  GcHeaderDivider.BevelOuter := bvNone;
  GcHeaderDivider.ParentBackground := False;
  GcHeaderDivider.StyleElements := [];
  GcHeaderDivider.Color := StrToColor('#E4E4E7');

  WizardForm.OuterNotebook.Left := 0;
  WizardForm.OuterNotebook.Top := ScaleY(122);
  WizardForm.OuterNotebook.Width := WizardForm.ClientWidth;
  WizardForm.OuterNotebook.Height := WizardForm.ClientHeight - ScaleY(122) - ScaleY(58);
  WizardForm.InnerPage.Color := StrToColor('#FFFFFF');
  WizardForm.InnerNotebook.Left := MarginX;
  WizardForm.InnerNotebook.Top := ScaleY(8);
  WizardForm.InnerNotebook.Width := WizardForm.OuterNotebook.Width - (MarginX * 2);
  WizardForm.InnerNotebook.Height := WizardForm.OuterNotebook.Height - ScaleY(14);
  WizardForm.SelectTasksPage.Color := StrToColor('#FFFFFF');
  WizardForm.InstallingPage.Color := StrToColor('#FFFFFF');

  GcTasksCard := TPanel.Create(WizardForm.SelectTasksPage);
  GcTasksCard.Parent := WizardForm.SelectTasksPage;
  GcTasksCard.Left := 0;
  GcTasksCard.Top := ScaleY(6);
  GcTasksCard.Width := WizardForm.InnerNotebook.Width;
  GcTasksCard.Height := ScaleY(210);
  GcTasksCard.BevelOuter := bvNone;
  GcTasksCard.BevelKind := bkFlat;
  GcTasksCard.ParentBackground := False;
  GcTasksCard.StyleElements := [];
  GcTasksCard.Color := StrToColor('#F4F4F5');

  GcTasksCaption := TNewStaticText.Create(GcTasksCard);
  GcTasksCaption.Parent := GcTasksCard;
  GcTasksCaption.AutoSize := False;
  GcTasksCaption.Alignment := taRightJustify;
  GcTasksCaption.Left := ScaleX(14);
  GcTasksCaption.Top := ScaleY(14);
  GcTasksCaption.Width := GcTasksCard.Width - ScaleX(28);
  GcTasksCaption.Height := ScaleY(22);
  GcTasksCaption.Font.Name := 'Segoe UI';
  GcTasksCaption.Font.Size := 10;
  GcTasksCaption.Font.Style := [fsBold];
  GcTasksCaption.Font.Color := StrToColor('#18181B');
  GcTasksCaption.StyleElements := [];
  GcTasksCaption.Caption := 'אפשרויות הפעלה והתקנה';

  WizardForm.TasksList.Parent := GcTasksCard;
  WizardForm.TasksList.Left := ScaleX(12);
  WizardForm.TasksList.Top := ScaleY(44);
  WizardForm.TasksList.Width := GcTasksCard.Width - ScaleX(24);
  WizardForm.TasksList.Height := ScaleY(152);
  WizardForm.TasksList.BorderStyle := bsNone;
  WizardForm.TasksList.Color := StrToColor('#F4F4F5');
  WizardForm.TasksList.Flat := True;
  WizardForm.TasksList.ShowLines := False;
  WizardForm.TasksList.Font.Name := 'Segoe UI';
  WizardForm.TasksList.Font.Size := 10;
  WizardForm.TasksList.Font.Color := StrToColor('#18181B');

  GcInstallCard := TPanel.Create(WizardForm.InstallingPage);
  GcInstallCard.Parent := WizardForm.InstallingPage;
  GcInstallCard.Left := 0;
  GcInstallCard.Top := ScaleY(24);
  GcInstallCard.Width := WizardForm.InnerNotebook.Width;
  GcInstallCard.Height := ScaleY(186);
  GcInstallCard.BevelOuter := bvNone;
  GcInstallCard.BevelKind := bkFlat;
  GcInstallCard.ParentBackground := False;
  GcInstallCard.StyleElements := [];
  GcInstallCard.Color := StrToColor('#F4F4F5');

  GcInstallTitle := TNewStaticText.Create(GcInstallCard);
  GcInstallTitle.Parent := GcInstallCard;
  GcInstallTitle.AutoSize := False;
  GcInstallTitle.Alignment := taRightJustify;
  GcInstallTitle.Left := ScaleX(16);
  GcInstallTitle.Top := ScaleY(20);
  GcInstallTitle.Width := GcInstallCard.Width - ScaleX(32);
  GcInstallTitle.Height := ScaleY(24);
  GcInstallTitle.Font.Name := 'Segoe UI';
  GcInstallTitle.Font.Size := 10;
  GcInstallTitle.Font.Style := [fsBold];
  GcInstallTitle.Font.Color := StrToColor('#18181B');
  GcInstallTitle.StyleElements := [];
  GcInstallTitle.Caption := 'מתקין את קבצי המערכת במחשב...';

  WizardForm.StatusLabel.Parent := GcInstallCard;
  WizardForm.StatusLabel.Left := ScaleX(16);
  WizardForm.StatusLabel.Top := ScaleY(54);
  WizardForm.StatusLabel.Width := GcInstallCard.Width - ScaleX(32);
  WizardForm.StatusLabel.Font.Name := 'Segoe UI';
  WizardForm.StatusLabel.Font.Size := 9;

  WizardForm.FilenameLabel.Parent := GcInstallCard;
  WizardForm.FilenameLabel.Left := ScaleX(16);
  WizardForm.FilenameLabel.Top := ScaleY(78);
  WizardForm.FilenameLabel.Width := GcInstallCard.Width - ScaleX(32);
  WizardForm.FilenameLabel.Font.Name := 'Segoe UI';
  WizardForm.FilenameLabel.Font.Size := 8;

  WizardForm.ProgressGauge.Parent := GcInstallCard;
  WizardForm.ProgressGauge.Left := ScaleX(16);
  WizardForm.ProgressGauge.Top := ScaleY(112);
  WizardForm.ProgressGauge.Width := GcInstallCard.Width - ScaleX(32);
  WizardForm.ProgressGauge.Height := ScaleY(24);

  WizardForm.Bevel.Top := WizardForm.ClientHeight - ScaleY(58);
  WizardForm.Bevel.Left := MarginX;
  WizardForm.Bevel.Width := WizardForm.ClientWidth - (MarginX * 2);
  WizardForm.NextButton.Width := ScaleX(150);
  WizardForm.NextButton.Height := ScaleY(34);
  WizardForm.NextButton.Top := WizardForm.ClientHeight - ScaleY(46);
  WizardForm.CancelButton.Width := ScaleX(96);
  WizardForm.CancelButton.Height := ScaleY(34);
  WizardForm.CancelButton.Top := WizardForm.ClientHeight - ScaleY(46);
  WizardForm.BackButton.Visible := False;
  UpdateGcStepBar(1);
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if GcUseWebUI then
  begin
    if CurPageID = wpSelectTasks then
    begin
      if (not IsGcUpdateMode()) and (WizardForm.TasksList.Items.Count >= 3) then
      begin
        WizardForm.TasksList.Checked[0] := GcTaskDesktop;
        WizardForm.TasksList.Checked[1] := GcTaskAutoStart;
        WizardForm.TasksList.Checked[2] := GcTaskTray;
      end;
      PostMessageW(WizardForm.NextButton.Handle, $00F5, 0, 0);
    end
    else if (CurPageID = wpReady) or (CurPageID = wpWelcome) or (CurPageID = wpSelectDir) or (CurPageID = wpSelectProgramGroup) or (CurPageID = wpPreparing) then
    begin
      PostMessageW(WizardForm.NextButton.Handle, $00F5, 0, 0);
    end;
    Exit;
  end;

  WizardForm.BackButton.Visible := False;
  if CurPageID = wpSelectTasks then
  begin
    UpdateGcStepBar(1);
    if GcTitleLabel <> nil then GcTitleLabel.Caption := 'ברוכים הבאים ל-Gemini Control';
    if GcSubLabel <> nil then GcSubLabel.Caption := 'שלב 1 מתוך 4 — בחר את העדפות ההתקנה וההפעלה במחשב';
    WizardForm.NextButton.Caption := 'המשך והתקן';
  end
  else if CurPageID = wpReady then
  begin
    if IsGcUpdateMode() then
    begin
      UpdateGcStepBar(2);
      if GcTitleLabel <> nil then GcTitleLabel.Caption := 'מעדכן את Gemini Control';
      if GcSubLabel <> nil then GcSubLabel.Caption := 'מתקין את הגרסה החדשה...';
      PostMessageW(WizardForm.NextButton.Handle, $00F5, 0, 0);
    end;
  end
  else if CurPageID = wpInstalling then
  begin
    UpdateGcStepBar(2);
    if GcTitleLabel <> nil then GcTitleLabel.Caption := 'מתקין את Gemini Control';
    if GcSubLabel <> nil then GcSubLabel.Caption := 'שלב 2 מתוך 4 — התקנת הקבצים במחשב, נמשיך מיד לחיבור גוגל...';
  end;
end;

procedure CancelButtonClick(CurPageID: Integer; var Cancel, Confirm: Boolean);
begin
  if GcUseWebUI then
  begin
    Confirm := False;
    Cancel := True;
  end;
end;

procedure CurInstallProgressChanged(CurProgress, MaxProgress: Integer);
var
  Pct: Integer;
  NowTick: Cardinal;
  Lines: TArrayOfString;
begin
  if not GcUseWebUI then Exit;

  if FileExists(GcIpcDir + '\cancel.flag') and (not GcCancelPosted) then
  begin
    GcCancelPosted := True;
    PostMessageW(WizardForm.CancelButton.Handle, $00F5, 0, 0);
    Exit;
  end;

  if MaxProgress <= 0 then Exit;
  Pct := Round((CurProgress * 100.0) / MaxProgress);
  if Pct < 0 then Pct := 0;
  if Pct > 99 then Pct := 99;

  NowTick := GetTickCount();
  if (Pct <> GcLastPct) or (NowTick - GcLastProgressTick >= 85) then
  begin
    GcLastPct := Pct;
    GcLastProgressTick := NowTick;
    SetArrayLength(Lines, 2);
    Lines[0] := IntToStr(Pct);
    Lines[1] := WizardForm.FilenameLabel.Caption;
    SaveStringsToUTF8File(GcIpcDir + '\progress.txt', Lines, False);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  DataDir: string;
  PrefsPath: string;
  JsonText: string;
  AutoStartSel: Boolean;
  TraySel: Boolean;
  ExePath: string;
  LaunchParams: string;
  ErrCode: Integer;
  WinX, WinY, WinW, WinH: Integer;
  DoneLines: TArrayOfString;
begin
  if CurStep = ssPostInstall then
  begin
    DataDir := ExpandConstant('{localappdata}\GeminiControl');
    if not DirExists(DataDir) then
      ForceDirectories(DataDir);

    if GcUseWebUI then
    begin
      AutoStartSel := GcTaskAutoStart;
      TraySel := GcTaskTray;
    end
    else
    begin
      AutoStartSel := WizardIsTaskSelected('autostart');
      TraySel := WizardIsTaskSelected('minimizetray');
    end;

    if not IsGcUpdateMode() then
    begin
      if not AutoStartSel then
        RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'GeminiControl');

      PrefsPath := DataDir + '\installer_prefs.json';
      JsonText := '{' + #13#10 +
        '  "auto_start_windows": ' + BoolToJson(AutoStartSel) + ',' + #13#10 +
        '  "minimize_to_tray": ' + BoolToJson(TraySel) + #13#10 +
        '}';
      SaveStringToFile(PrefsPath, JsonText, False);
    end;

    if GcUseWebUI then
    begin
      LoadWebUiBounds(GcIpcDir + '\bounds.txt', WinX, WinY, WinW, WinH);
      SetArrayLength(DoneLines, 1);
      DoneLines[0] := '1';
      SaveStringsToUTF8File(GcIpcDir + '\done.flag', DoneLines, False);
    end
    else
    begin
      WinX := WizardForm.Left;
      WinY := WizardForm.Top;
      WinW := WizardForm.Width;
      WinH := WizardForm.Height;
    end;

    if (not WizardSilent()) or IsGcUpdateMode() then
    begin
      ExePath := ExpandConstant('{app}\{#MyAppExeName}');
      if IsGcUpdateMode() then
      begin
        LaunchParams := '--port 9988 --from-installer';
      end
      else if (WinX >= 0) and (WinY >= 0) then
      begin
        LaunchParams :=
          '--port 9988 --from-installer --onboarding-step=3' +
          ' --win-x=' + IntToStr(WinX) +
          ' --win-y=' + IntToStr(WinY) +
          ' --win-w=' + IntToStr(WinW) +
          ' --win-h=' + IntToStr(WinH);
      end
      else
      begin
        LaunchParams := '--port 9988 --from-installer --onboarding-step=3';
      end;
      Exec(ExePath, LaunchParams, '', SW_SHOWNORMAL, ewNoWait, ErrCode);
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: string;
begin
  if CurUninstallStep = usUninstall then
  begin
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'GeminiControl');
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\GeminiControl');
    if DirExists(DataDir) then
    begin
      if MsgBox(
        'האם למחוק גם את נתוני המשתמש האישיים (הגדרות, חשבונות גוגל, פרופילים וגיבויים) בתיקייה:' + #13#10 +
        DataDir + #13#10#13#10 +
        'בחר "לא" כדי לשמור את הנתונים לשדרוג או התקנה חוזרת.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DelTree(DataDir, True, True, True);
      end;
    end;
  end;
end;

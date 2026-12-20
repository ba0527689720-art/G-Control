using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace GeminiControlSetupUI
{
    internal sealed class WizardForm : Form
    {
        [DllImport("user32.dll")]
        private static extern bool ReleaseCapture();

        [DllImport("user32.dll")]
        private static extern IntPtr SendMessage(IntPtr hWnd, int Msg, IntPtr wParam, IntPtr lParam);

        [DllImport("gdi32.dll")]
        private static extern IntPtr CreateRoundRectRgn(int nLeftRect, int nTopRect, int nRightRect, int nBottomRect, int nWidthEllipse, int nHeightEllipse);

        [DllImport("user32.dll")]
        private static extern int SetWindowRgn(IntPtr hWnd, IntPtr hRgn, bool bRedraw);

        private const int WM_NCLBUTTONDOWN = 0x00A1;
        private const int HTCAPTION = 0x0002;

        private readonly string _ipcDir;
        private readonly string _userDataDir;
        private readonly bool _updateMode;
        private WebView2 _web;
        private Timer _pollTimer;
        private Timer _closeTimer;
        private bool _readyWritten;
        private bool _doneHandled;
        private bool _cancelRequested;
        private bool _initFailed;
        private int _lastPct = -1;
        private string _lastFile = "";
        private float _dpiScale = 1.0f;

        public WizardForm(string ipcDir, bool updateMode)
        {
            _ipcDir = ipcDir;
            _updateMode = updateMode;
            _userDataDir = Path.Combine(Path.GetTempPath(), "gc_setup_wv2_" + Process.GetCurrentProcess().Id);

            Text = updateMode ? "עדכון Gemini Control" : "התקנת Gemini Control";
            ShowInTaskbar = true;
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.Manual;
            BackColor = Color.White;

            try
            {
                string icoPath = Path.Combine(_ipcDir, "robot_icon.ico");
                if (File.Exists(icoPath))
                {
                    Icon = new Icon(icoPath);
                }
                else
                {
                    Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                }
            }
            catch { }

            using (Graphics g = CreateGraphics())
            {
                _dpiScale = Math.Max(1.0f, g.DpiX / 96.0f);
            }

            int w = (int)Math.Round(660 * _dpiScale);
            int h = (int)Math.Round(540 * _dpiScale);
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int x = wa.Left + Math.Max(0, (wa.Width - w) / 2);
            int y = wa.Top + Math.Max(0, (wa.Height - h) / 2);
            Bounds = new Rectangle(x, y, w, h);
            ApplyRoundedRegion();

            _web = new WebView2();
            _web.Dock = DockStyle.Fill;
            _web.DefaultBackgroundColor = Color.White;
            Controls.Add(_web);

            LocationChanged += delegate { WriteBounds(); };
            SizeChanged += delegate { ApplyRoundedRegion(); WriteBounds(); };
            Shown += async delegate
            {
                WriteBounds();
                await InitWebViewAsync();
            };

            FormClosing += delegate
            {
                if (!_doneHandled && !_cancelRequested && !_initFailed)
                {
                    WriteCancelFlag();
                }
                CleanupResources();
            };
        }

        private void ApplyRoundedRegion()
        {
            try
            {
                int r = (int)Math.Round(18 * _dpiScale);
                IntPtr hrgn = CreateRoundRectRgn(0, 0, Width + 1, Height + 1, r, r);
                if (hrgn != IntPtr.Zero)
                {
                    SetWindowRgn(Handle, hrgn, true);
                }
            }
            catch { }
        }

        private async System.Threading.Tasks.Task InitWebViewAsync()
        {
            try
            {
                Directory.CreateDirectory(_userDataDir);
                var env = await CoreWebView2Environment.CreateAsync(null, _userDataDir);
                await _web.EnsureCoreWebView2Async(env);

                var settings = _web.CoreWebView2.Settings;
                settings.AreDefaultContextMenusEnabled = false;
                settings.AreDevToolsEnabled = false;
                settings.IsZoomControlEnabled = false;
                settings.IsStatusBarEnabled = false;

                _web.CoreWebView2.WebMessageReceived += OnWebMessageReceived;
                _web.CoreWebView2.NavigationCompleted += delegate(object s, CoreWebView2NavigationCompletedEventArgs args)
                {
                    if (!args.IsSuccess && !_readyWritten)
                    {
                        _initFailed = true;
                        WriteErrorFlag("NavigationCompleted failed: " + args.WebErrorStatus);
                        Environment.ExitCode = 2;
                        Close();
                        return;
                    }
                    if (!_readyWritten)
                    {
                        _readyWritten = true;
                        if (_updateMode)
                        {
                            try { _web.CoreWebView2.ExecuteScriptAsync("window.__gcEnterUpdateMode && window.__gcEnterUpdateMode();"); } catch { }
                        }
                        WriteFlag("ready.flag");
                    }
                };

                string htmlPath = Path.Combine(_ipcDir, "installer_ui.html");
                _web.CoreWebView2.Navigate(new Uri(htmlPath).AbsoluteUri + (_updateMode ? "?update=1" : ""));

                _pollTimer = new Timer();
                _pollTimer.Interval = 70;
                _pollTimer.Tick += OnPollTick;
                _pollTimer.Start();
            }
            catch (Exception ex)
            {
                _initFailed = true;
                WriteErrorFlag(ex.ToString());
                Environment.ExitCode = 2;
                Close();
            }
        }

        private void OnWebMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            try
            {
                string raw = e.TryGetWebMessageAsString() ?? "";
                if (raw.IndexOf("\"type\":\"drag\"", StringComparison.Ordinal) >= 0)
                {
                    ReleaseCapture();
                    SendMessage(Handle, WM_NCLBUTTONDOWN, (IntPtr)HTCAPTION, IntPtr.Zero);
                    WriteBounds();
                }
                else if (raw.IndexOf("\"type\":\"minimize\"", StringComparison.Ordinal) >= 0)
                {
                    WindowState = FormWindowState.Minimized;
                }
                else if (raw.IndexOf("\"type\":\"cancel\"", StringComparison.Ordinal) >= 0)
                {
                    _cancelRequested = true;
                    WriteCancelFlag();
                    Close();
                }
                else if (raw.IndexOf("\"type\":\"start_install\"", StringComparison.Ordinal) >= 0)
                {
                    bool desk = raw.IndexOf("\"desktopicon\":true", StringComparison.Ordinal) >= 0;
                    bool auto = raw.IndexOf("\"autostart\":true", StringComparison.Ordinal) >= 0;
                    bool tray = raw.IndexOf("\"minimizetray\":true", StringComparison.Ordinal) >= 0;
                    WriteBounds();
                    string content =
                        "desktopicon=" + (desk ? "1" : "0") + "\r\n" +
                        "autostart=" + (auto ? "1" : "0") + "\r\n" +
                        "minimizetray=" + (tray ? "1" : "0") + "\r\n";
                    WriteTextAtomic(Path.Combine(_ipcDir, "step1.txt"), content);
                }
            }
            catch { }
        }

        private void OnPollTick(object sender, EventArgs e)
        {
            if (_doneHandled) return;

            try
            {
                string progPath = Path.Combine(_ipcDir, "progress.txt");
                if (File.Exists(progPath))
                {
                    string txt = ReadTextShared(progPath);
                    if (!string.IsNullOrEmpty(txt))
                    {
                        string[] lines = txt.Replace("\r\n", "\n").Split('\n');
                        int pct = 0;
                        if (lines.Length >= 1) int.TryParse(lines[0].Trim(), out pct);
                        string file = lines.Length >= 2 ? lines[1].Trim() : "";
                        if (pct != _lastPct || file != _lastFile)
                        {
                            _lastPct = pct;
                            _lastFile = file;
                            PushProgress(pct, file, false);
                        }
                    }
                }
            }
            catch { }

            try
            {
                string donePath = Path.Combine(_ipcDir, "done.flag");
                if (File.Exists(donePath))
                {
                    _doneHandled = true;
                    _pollTimer.Stop();
                    WriteBounds();
                    PushProgress(100, _lastFile, true);
                    _closeTimer = new Timer();
                    _closeTimer.Interval = 650;
                    _closeTimer.Tick += delegate
                    {
                        _closeTimer.Stop();
                        Close();
                    };
                    _closeTimer.Start();
                }
            }
            catch { }
        }

        private void PushProgress(int pct, string file, bool finished)
        {
            try
            {
                if (_web != null && _web.CoreWebView2 != null)
                {
                    string jsFile = EscapeJs(file ?? "");
                    string script = "window.__gcSetInstallProgress && window.__gcSetInstallProgress(" +
                        pct + ", \"" + jsFile + "\", " + (finished ? "true" : "false") + ");";
                    _web.CoreWebView2.ExecuteScriptAsync(script);
                }
            }
            catch { }
        }

        private static string EscapeJs(string s)
        {
            return (s ?? "")
                .Replace("\\", "\\\\")
                .Replace("\"", "\\\"")
                .Replace("\r", "")
                .Replace("\n", " ");
        }

        private void WriteBounds()
        {
            try
            {
                if (WindowState == FormWindowState.Minimized) return;
                string txt =
                    "x=" + Left + "\r\n" +
                    "y=" + Top + "\r\n" +
                    "w=" + Width + "\r\n" +
                    "h=" + Height + "\r\n";
                WriteTextAtomic(Path.Combine(_ipcDir, "bounds.txt"), txt);
            }
            catch { }
        }

        private void WriteCancelFlag()
        {
            WriteFlag("cancel.flag");
        }

        private void WriteErrorFlag(string details)
        {
            try
            {
                WriteTextAtomic(Path.Combine(_ipcDir, "error.flag"), (details ?? "unknown error") + Environment.NewLine);
            }
            catch { }
        }

        private void WriteFlag(string name)
        {
            try
            {
                WriteTextAtomic(Path.Combine(_ipcDir, name), "1\r\n");
            }
            catch { }
        }

        private static void WriteTextAtomic(string path, string content)
        {
            string tmp = path + ".tmp";
            File.WriteAllText(tmp, content, new UTF8Encoding(false));
            if (File.Exists(path)) File.Delete(path);
            File.Move(tmp, path);
        }

        private static string ReadTextShared(string path)
        {
            using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var sr = new StreamReader(fs, Encoding.UTF8, true))
            {
                return sr.ReadToEnd();
            }
        }

        private void CleanupResources()
        {
            try { if (_pollTimer != null) _pollTimer.Stop(); } catch { }
            try { if (_closeTimer != null) _closeTimer.Stop(); } catch { }
            try { if (_web != null) _web.Dispose(); } catch { }
            try { if (Directory.Exists(_userDataDir)) Directory.Delete(_userDataDir, true); } catch { }
        }
    }

    internal static class Program
    {
        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        [STAThread]
        private static int Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            string ipcDir = AppDomain.CurrentDomain.BaseDirectory;
            bool updateMode = false;
            foreach (string a in args)
            {
                if (a.StartsWith("--ipc=", StringComparison.OrdinalIgnoreCase))
                {
                    ipcDir = a.Substring(6).Trim('"');
                }
                else if (string.Equals(a, "--update", StringComparison.OrdinalIgnoreCase))
                {
                    updateMode = true;
                }
            }

            if (string.IsNullOrEmpty(ipcDir) || !Directory.Exists(ipcDir))
            {
                return 3;
            }

            Application.ThreadException += delegate(object s, System.Threading.ThreadExceptionEventArgs teArgs)
            {
                try { File.WriteAllText(Path.Combine(ipcDir, "error.flag"), teArgs.Exception.ToString(), new UTF8Encoding(false)); } catch { }
            };
            AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs ueArgs)
            {
                try { File.WriteAllText(Path.Combine(ipcDir, "error.flag"), Convert.ToString(ueArgs.ExceptionObject), new UTF8Encoding(false)); } catch { }
            };

            Application.Run(new WizardForm(ipcDir, updateMode));
            return Environment.ExitCode;
        }
    }
}

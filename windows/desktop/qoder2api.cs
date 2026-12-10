// qoder2api — Native Windows Desktop App (WinForms + Edge WebView2 + System Tray)
// Compiles with built-in .NET Framework 4.x csc.exe (C# 5.0 compatible).

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Management;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: AssemblyTitle("qoder2api")]
[assembly: AssemblyDescription("qoder2api Desktop Application (WebView2 + System Tray)")]
[assembly: AssemblyProduct("qoder2api")]
[assembly: AssemblyVersion("1.1.13.0")]
[assembly: AssemblyFileVersion("1.1.13.0")]

namespace qoder2apiDesktop
{
    internal static class NativeMethods
    {
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool SetDllDirectory(string lpPathName);

        [DllImport("dwmapi.dll", PreserveSig = true)]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CreateFileW(
            string lpFileName,
            uint dwDesiredAccess,
            uint dwShareMode,
            ref SECURITY_ATTRIBUTES lpSecurityAttributes,
            uint dwCreationDisposition,
            uint dwFlagsAndAttributes,
            IntPtr hTemplateFile);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool CreateProcessW(
            string lpApplicationName,
            StringBuilder lpCommandLine,
            IntPtr lpProcessAttributes,
            IntPtr lpThreadAttributes,
            bool bInheritHandles,
            uint dwCreationFlags,
            IntPtr lpEnvironment,
            string lpCurrentDirectory,
            ref STARTUPINFO lpStartupInfo,
            out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool CloseHandle(IntPtr hObject);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

        public const uint WAIT_OBJECT_0 = 0x00000000;

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool AttachConsole(uint dwProcessId);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool FreeConsole();

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool GenerateConsoleCtrlEvent(uint dwCtrlEvent, uint dwProcessGroupId);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool SetConsoleCtrlHandler(IntPtr handlerRoutine, bool add);

        public const uint CTRL_BREAK_EVENT = 1;

        [StructLayout(LayoutKind.Sequential)]
        public struct SECURITY_ATTRIBUTES
        {
            public int nLength;
            public IntPtr lpSecurityDescriptor;
            public bool bInheritHandle;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct STARTUPINFO
        {
            public int cb;
            public string lpReserved;
            public string lpDesktop;
            public string lpTitle;
            public int dwX;
            public int dwY;
            public int dwXSize;
            public int dwYSize;
            public int dwXCountChars;
            public int dwYCountChars;
            public int dwFillAttribute;
            public int dwFlags;
            public short wShowWindow;
            public short cbReserved2;
            public IntPtr lpReserved2;
            public IntPtr hStdInput;
            public IntPtr hStdOutput;
            public IntPtr hStdError;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct PROCESS_INFORMATION
        {
            public IntPtr hProcess;
            public IntPtr hThread;
            public int dwProcessId;
            public int dwThreadId;
        }

        public static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);
        public const uint FILE_APPEND_DATA = 0x0004;
        public const uint GENERIC_READ = 0x80000000;
        public const uint FILE_SHARE_READ = 0x00000001;
        public const uint FILE_SHARE_WRITE = 0x00000002;
        public const uint FILE_SHARE_DELETE = 0x00000004;
        public const uint OPEN_ALWAYS = 4;
        public const uint OPEN_EXISTING = 3;
        public const uint FILE_ATTRIBUTE_NORMAL = 0x80;
        public const int STARTF_USESTDHANDLES = 0x00000100;
        public const int STARTF_USESHOWWINDOW = 0x00000001;
        public const short SW_HIDE = 0;
        public const uint CREATE_NO_WINDOW = 0x08000000;
        public const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
        public const uint CREATE_NEW_PROCESS_GROUP = 0x00000200;

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr GetCurrentProcess();

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool SetProcessWorkingSetSize(IntPtr hProcess, IntPtr dwMinimumWorkingSetSize, IntPtr dwMaximumWorkingSetSize);

        public static void TrimProcessMemory()
        {
            try
            {
                GC.Collect();
                GC.WaitForPendingFinalizers();
                GC.Collect();
                SetProcessWorkingSetSize(GetCurrentProcess(), new IntPtr(-1), new IntPtr(-1));
            }
            catch { }
        }

        public const int SW_SHOWNORMAL = 1;
        public const int SW_RESTORE = 9;
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWA_CAPTION_COLOR = 35;

        public static void ApplyDarkTitleBar(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return;
            try
            {
                int enabled = 1;
                if (DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref enabled, sizeof(int)) != 0)
                {
                    DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, ref enabled, sizeof(int));
                }
                // Match qoder2api's #09090B obsidian dark canvas on Windows 11 (COLORREF = 0x00BBGGRR)
                int captionColor = 0x000B0909;
                DwmSetWindowAttribute(hwnd, DWMWA_CAPTION_COLOR, ref captionColor, sizeof(int));
                int borderColor = 0x00242220;
                DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ref borderColor, sizeof(int));
            }
            catch
            {
                // Ignore on older Windows builds
            }
        }
    }

    internal sealed class DesktopPrefs
    {
        public int Port = 8790;
        public string NetworkMode = "direct"; // "direct" or "system"
        public int WindowWidth = 1320;
        public int WindowHeight = 840;
        public int WindowX = -1;
        public int WindowY = -1;
        public bool Maximized = false;
        public bool TrayHintShown = false;

        public static DesktopPrefs Load(string path)
        {
            DesktopPrefs prefs = new DesktopPrefs();
            try
            {
                if (!File.Exists(path)) return prefs;
                string raw = File.ReadAllText(path, Encoding.UTF8);
                JavaScriptSerializer ser = new JavaScriptSerializer();
                Dictionary<string, object> map = ser.Deserialize<Dictionary<string, object>>(raw);
                if (map == null) return prefs;

                prefs.Port = ReadInt(map, "port", prefs.Port, 1024, 65535);
                string nm = ReadString(map, "networkMode", prefs.NetworkMode).ToLowerInvariant();
                prefs.NetworkMode = (nm == "system" || nm == "proxy") ? "system" : "direct";
                prefs.WindowWidth = ReadInt(map, "windowWidth", prefs.WindowWidth, 800, 4096);
                prefs.WindowHeight = ReadInt(map, "windowHeight", prefs.WindowHeight, 560, 2160);
                prefs.WindowX = ReadInt(map, "windowX", prefs.WindowX, -4000, 10000);
                prefs.WindowY = ReadInt(map, "windowY", prefs.WindowY, -4000, 10000);
                prefs.Maximized = ReadBool(map, "maximized", prefs.Maximized);
                prefs.TrayHintShown = ReadBool(map, "trayHintShown", prefs.TrayHintShown);
            }
            catch
            {
                // Fallback to defaults
            }
            return prefs;
        }

        public void Save(string path)
        {
            try
            {
                string dir = Path.GetDirectoryName(path);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
                {
                    Directory.CreateDirectory(dir);
                }
                Dictionary<string, object> map = new Dictionary<string, object>();
                map["port"] = Port;
                map["networkMode"] = NetworkMode;
                map["windowWidth"] = WindowWidth;
                map["windowHeight"] = WindowHeight;
                map["windowX"] = WindowX;
                map["windowY"] = WindowY;
                map["maximized"] = Maximized;
                map["trayHintShown"] = TrayHintShown;
                JavaScriptSerializer ser = new JavaScriptSerializer();
                File.WriteAllText(path, ser.Serialize(map), Encoding.UTF8);
            }
            catch
            {
                // Non-fatal
            }
        }

        private static int ReadInt(Dictionary<string, object> map, string key, int def, int min, int max)
        {
            object val;
            if (!map.TryGetValue(key, out val) || val == null) return def;
            try
            {
                int n = Convert.ToInt32(val);
                if (n < min || n > max) return def;
                return n;
            }
            catch { return def; }
        }

        private static string ReadString(Dictionary<string, object> map, string key, string def)
        {
            object val;
            if (!map.TryGetValue(key, out val) || val == null) return def;
            return Convert.ToString(val) ?? def;
        }

        private static bool ReadBool(Dictionary<string, object> map, string key, bool def)
        {
            object val;
            if (!map.TryGetValue(key, out val) || val == null) return def;
            try { return Convert.ToBoolean(val); }
            catch { return def; }
        }
    }

    internal sealed class HealthSnapshot
    {
        public bool Online;
        public string Version = "";
        public string Realm = "";
        public int Accounts;
        public int Ready;
        public bool ProxyEnabled;
        public int Pid;
        public string Error = "";
    }

    internal sealed class GatewaySupervisor
    {
        private readonly string _repoDir;
        private readonly string _logsDir;
        private readonly string _pidFile;
        private readonly object _sync = new object();
        private readonly SemaphoreSlim _opLock = new SemaphoreSlim(1, 1);
        private Process _ownedProc;
        private int _knownPid;
        private bool _userStopped;

        public string RepoDir { get { return _repoDir; } }
        public string LogsDir { get { return _logsDir; } }
        public int Port { get; private set; }
        public string NetworkMode { get; private set; }
        public bool UserStopped { get { return _userStopped; } }

        public GatewaySupervisor(string repoDir, int port, string networkMode)
        {
            _repoDir = repoDir;
            _logsDir = Path.Combine(repoDir, "logs");
            _pidFile = Path.Combine(repoDir, "qoder-proxy.pid");
            Port = port;
            NetworkMode = networkMode == "system" ? "system" : "direct";
        }

        public string BaseUrl
        {
            get { return string.Format("http://127.0.0.1:{0}", Port); }
        }

        public void SetNetworkMode(string mode)
        {
            NetworkMode = (mode == "system") ? "system" : "direct";
        }

        public string FindPythonExecutable()
        {
            // 1. Embedded/bundled python in repo
            string bundled = Path.Combine(_repoDir, "python", "python.exe");
            if (File.Exists(bundled)) return bundled;

            // 2. PATH lookup
            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string rawDir in pathEnv.Split(';'))
            {
                string dir = (rawDir ?? "").Trim().Trim('"');
                if (string.IsNullOrEmpty(dir)) continue;
                try
                {
                    string cand = Path.Combine(dir, "python.exe");
                    if (File.Exists(cand) && !cand.ToLowerInvariant().Contains("windowsapps"))
                    {
                        return cand;
                    }
                }
                catch { }
            }

            // 3. Standard per-user Python 3.x install folders (newest first)
            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string pyRoot = Path.Combine(localApp, "Programs", "Python");
            if (Directory.Exists(pyRoot))
            {
                string[] dirs = Directory.GetDirectories(pyRoot, "Python3*");
                Array.Sort(dirs);
                Array.Reverse(dirs);
                foreach (string d in dirs)
                {
                    string cand = Path.Combine(d, "python.exe");
                    if (File.Exists(cand)) return cand;
                }
            }

            // 4. Fallback to python.exe on PATH
            return "python.exe";
        }

        public HealthSnapshot ProbeHealth(int timeoutMs)
        {
            HealthSnapshot snap = new HealthSnapshot();
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(BaseUrl + "/health");
                req.Method = "GET";
                req.Timeout = timeoutMs;
                req.ReadWriteTimeout = timeoutMs;
                req.Proxy = null; // Always bypass system proxy for localhost!
                req.Accept = "application/json";

                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                using (Stream st = resp.GetResponseStream())
                using (StreamReader sr = new StreamReader(st, Encoding.UTF8))
                {
                    string body = sr.ReadToEnd();
                    JavaScriptSerializer ser = new JavaScriptSerializer();
                    Dictionary<string, object> map = ser.Deserialize<Dictionary<string, object>>(body);
                    if (map != null && map.ContainsKey("ok") && Convert.ToBoolean(map["ok"]))
                    {
                        snap.Online = true;
                        snap.Version = map.ContainsKey("version") ? Convert.ToString(map["version"]) : "";
                        snap.Realm = map.ContainsKey("realm") ? Convert.ToString(map["realm"]) : "";
                        snap.Accounts = map.ContainsKey("accounts") ? Convert.ToInt32(map["accounts"]) : 0;
                        snap.Ready = map.ContainsKey("accounts_ready") ? Convert.ToInt32(map["accounts_ready"]) : 0;
                        if (map.ContainsKey("pid") && map["pid"] != null)
                        {
                            snap.Pid = Convert.ToInt32(map["pid"]);
                        }
                        if (map.ContainsKey("env") && map["env"] is Dictionary<string, object>)
                        {
                            Dictionary<string, object> env = (Dictionary<string, object>)map["env"];
                            if (env.ContainsKey("proxy") && env["proxy"] != null)
                            {
                                snap.ProxyEnabled = Convert.ToBoolean(env["proxy"]);
                            }
                        }
                        if (snap.Pid <= 0)
                        {
                            snap.Pid = ReadPidFile();
                        }
                        if (snap.Pid > 0)
                        {
                            _knownPid = snap.Pid;
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                snap.Online = false;
                snap.Error = ex.Message;
            }
            return snap;
        }

        private int ReadPidFile()
        {
            try
            {
                if (!File.Exists(_pidFile)) return 0;
                string txt = File.ReadAllText(_pidFile, Encoding.UTF8).Trim();
                int pid;
                if (int.TryParse(txt, out pid) && pid > 0) return pid;
            }
            catch { }
            return 0;
        }

        private static string ReadSystemProxyUrl()
        {
            foreach (string key in new[] { "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy" })
            {
                string val = Environment.GetEnvironmentVariable(key);
                if (!string.IsNullOrWhiteSpace(val)) return val.Trim();
            }
            try
            {
                using (RegistryKey rk = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Internet Settings"))
                {
                    if (rk == null) return "";
                    object en = rk.GetValue("ProxyEnable");
                    if (en == null || Convert.ToInt32(en) == 0) return "";
                    string server = Convert.ToString(rk.GetValue("ProxyServer") ?? "").Trim();
                    if (string.IsNullOrEmpty(server)) return "";
                    // Handle "http=127.0.0.1:7890;https=127.0.0.1:7890" format
                    if (server.Contains("="))
                    {
                        string chosen = "";
                        foreach (string seg in server.Split(';'))
                        {
                            string s = seg.Trim();
                            if (s.StartsWith("https=", StringComparison.OrdinalIgnoreCase))
                            {
                                chosen = s.Substring(6).Trim();
                                break;
                            }
                            if (s.StartsWith("http=", StringComparison.OrdinalIgnoreCase) && string.IsNullOrEmpty(chosen))
                            {
                                chosen = s.Substring(5).Trim();
                            }
                        }
                        server = chosen;
                    }
                    if (string.IsNullOrEmpty(server)) return "";
                    if (!server.Contains("://")) server = "http://" + server;
                    return server;
                }
            }
            catch
            {
                return "";
            }
        }

        public bool EnsureRunning(out string errorMsg)
        {
            _opLock.Wait();
            try
            {
                errorMsg = "";
                _userStopped = false;

                HealthSnapshot existing = ProbeHealth(1200);
                if (existing.Online)
                {
                    return true;
                }

                return StartFreshCore(out errorMsg);
            }
            finally
            {
                _opLock.Release();
            }
        }

        public bool StartFresh(out string errorMsg)
        {
            _opLock.Wait();
            try
            {
                return StartFreshCore(out errorMsg);
            }
            finally
            {
                _opLock.Release();
            }
        }

        private bool StartFreshCore(out string errorMsg)
        {
            errorMsg = "";
            _userStopped = false;

            string scriptPath = Path.Combine(_repoDir, "qoder_proxy.py");
            if (!File.Exists(scriptPath))
            {
                errorMsg = "未找到网关核心文件：" + scriptPath;
                return false;
            }

            string pythonExe = FindPythonExecutable();
            if (!Directory.Exists(_logsDir))
            {
                Directory.CreateDirectory(_logsDir);
            }

            string outLog = Path.Combine(_logsDir, "gateway.log");
            string errLog = Path.Combine(_logsDir, "gateway.err.log");
            RotateLogIfLarge(outLog, 5 * 1024 * 1024);
            RotateLogIfLarge(errLog, 5 * 1024 * 1024);

            IntPtr hProcess = IntPtr.Zero;
            int spawnedPid = 0;

            try
            {
                lock (_sync)
                {
                    Dictionary<string, string> envMap = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    foreach (System.Collections.DictionaryEntry de in Environment.GetEnvironmentVariables())
                    {
                        string k = Convert.ToString(de.Key);
                        string v = Convert.ToString(de.Value);
                        if (!string.IsNullOrEmpty(k)) envMap[k] = v ?? "";
                    }

                    // Hardened defaults aligned with start-qoder-proxy.bat
                    SetEnvDefault(envMap, "PYTHONIOENCODING", "utf-8");
                    SetEnvDefault(envMap, "PYTHONUNBUFFERED", "1");
                    SetEnvDefault(envMap, "QD_IDENTITY_GUARD", "1");
                    SetEnvDefault(envMap, "QD_TRAFFIC_GUARD", "on");
                    SetEnvDefault(envMap, "QD_ADAPTIVE_THROTTLE", "on");
                    SetEnvDefault(envMap, "QD_STRUCTURED_TOOL_HISTORY_REALMS", "cn,intl");
                    SetEnvDefault(envMap, "QD_COSY_VERSION", "auto");
                    SetEnvDefault(envMap, "QD_COSY_CLI_PROFILE", "modern");
                    SetEnvDefault(envMap, "QD_COSY_NATIVE_UMID", "auto");
                    SetEnvDefault(envMap, "QD_INTL_GATEWAY", "https://api.qoder.sh");
                    SetEnvDefault(envMap, "QD_PASSTHROUGH_PARAMS", "1");
                    SetEnvDefault(envMap, "QD_SESSION_CACHE", "memory");
                    SetEnvDefault(envMap, "QD_PROXY_DEFAULT_REALM", "intl");
                    // Stdout/stderr are already redirected directly to gateway.log / gateway.err.log below.
                    envMap["QD_LOG_REDIRECTED"] = "1";
                    // Desktop provenance so the gateway & self-updater know this process is supervised by qoder2api.exe.
                    envMap["QD_DESKTOP_APP"] = "1";
                    envMap["QD_DESKTOP_PID"] = Process.GetCurrentProcess().Id.ToString();
                    envMap["QD_DESKTOP_EXE"] = Application.ExecutablePath ?? "";
                    envMap["QD_DESKTOP_PORT"] = Port.ToString();
                    envMap["QD_DESKTOP_TRAY"] = Program.StartInTray ? "1" : "0";

                    string[] proxyKeys = new[] { "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy" };
                    if (NetworkMode == "direct")
                    {
                        foreach (string k in proxyKeys) envMap.Remove(k);
                        envMap["QD_USE_PROXY"] = "0";
                    }
                    else
                    {
                        envMap["QD_USE_PROXY"] = "1";
                        string sysProxy = ReadSystemProxyUrl();
                        if (!string.IsNullOrEmpty(sysProxy))
                        {
                            envMap["HTTP_PROXY"] = sysProxy;
                            envMap["HTTPS_PROXY"] = sysProxy;
                        }
                    }

                    // Build sorted Unicode environment block (double-null terminated)
                    List<string> keys = new List<string>(envMap.Keys);
                    keys.Sort(StringComparer.OrdinalIgnoreCase);
                    StringBuilder envSb = new StringBuilder();
                    foreach (string k in keys)
                    {
                        envSb.Append(k).Append('=').Append(envMap[k]).Append('\0');
                    }
                    envSb.Append('\0');

                    IntPtr hNul = NativeMethods.INVALID_HANDLE_VALUE;
                    IntPtr hOut = NativeMethods.INVALID_HANDLE_VALUE;
                    IntPtr hErr = NativeMethods.INVALID_HANDLE_VALUE;
                    IntPtr envPtr = IntPtr.Zero;
                    try
                    {
                        NativeMethods.SECURITY_ATTRIBUTES sa = new NativeMethods.SECURITY_ATTRIBUTES();
                        sa.nLength = Marshal.SizeOf(typeof(NativeMethods.SECURITY_ATTRIBUTES));
                        sa.bInheritHandle = true;
                        sa.lpSecurityDescriptor = IntPtr.Zero;

                        uint share = NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE | NativeMethods.FILE_SHARE_DELETE;
                        hNul = NativeMethods.CreateFileW("NUL", NativeMethods.GENERIC_READ, share, ref sa,
                            NativeMethods.OPEN_EXISTING, NativeMethods.FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);
                        hOut = NativeMethods.CreateFileW(outLog, NativeMethods.FILE_APPEND_DATA, share, ref sa,
                            NativeMethods.OPEN_ALWAYS, NativeMethods.FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);
                        hErr = NativeMethods.CreateFileW(errLog, NativeMethods.FILE_APPEND_DATA, share, ref sa,
                            NativeMethods.OPEN_ALWAYS, NativeMethods.FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);

                        if (hOut == NativeMethods.INVALID_HANDLE_VALUE || hErr == NativeMethods.INVALID_HANDLE_VALUE)
                        {
                            errorMsg = "无法打开网关日志文件（Win32 错误 " + Marshal.GetLastWin32Error() + "）。";
                            return false;
                        }

                        NativeMethods.STARTUPINFO si = new NativeMethods.STARTUPINFO();
                        si.cb = Marshal.SizeOf(typeof(NativeMethods.STARTUPINFO));
                        si.dwFlags = NativeMethods.STARTF_USESTDHANDLES | NativeMethods.STARTF_USESHOWWINDOW;
                        si.wShowWindow = NativeMethods.SW_HIDE;
                        si.hStdInput = (hNul != NativeMethods.INVALID_HANDLE_VALUE) ? hNul : IntPtr.Zero;
                        si.hStdOutput = hOut;
                        si.hStdError = hErr;

                        string cmdLine = string.Format("\"{0}\" \"{1}\" --host 127.0.0.1 --port {2} --pid-file \"{3}\"",
                            pythonExe, scriptPath, Port, _pidFile);
                        StringBuilder cmdSb = new StringBuilder(cmdLine);

                        envPtr = Marshal.StringToHGlobalUni(envSb.ToString());
                        uint flags = NativeMethods.CREATE_NO_WINDOW | NativeMethods.CREATE_UNICODE_ENVIRONMENT | NativeMethods.CREATE_NEW_PROCESS_GROUP;
                        NativeMethods.PROCESS_INFORMATION pi;
                        bool started = NativeMethods.CreateProcessW(
                            null, cmdSb, IntPtr.Zero, IntPtr.Zero, true, flags, envPtr, _repoDir, ref si, out pi);
                        if (!started)
                        {
                            errorMsg = string.Format("启动 Python 网关失败 ({0})，Win32 错误码：{1}", pythonExe, Marshal.GetLastWin32Error());
                            return false;
                        }

                        NativeMethods.CloseHandle(pi.hThread);
                        // Keep hProcess open until the readiness probe completes so fast crashes are detected immediately.
                        hProcess = pi.hProcess;
                        spawnedPid = pi.dwProcessId;
                        _knownPid = spawnedPid;
                        if (_ownedProc != null)
                        {
                            try { _ownedProc.Dispose(); } catch { }
                            _ownedProc = null;
                        }
                        try { _ownedProc = Process.GetProcessById(spawnedPid); }
                        catch { _ownedProc = null; }
                    }
                    catch (Exception ex)
                    {
                        errorMsg = string.Format("启动 Python 网关失败 ({0})：{1}", pythonExe, ex.Message);
                        return false;
                    }
                    finally
                    {
                        if (envPtr != IntPtr.Zero) Marshal.FreeHGlobal(envPtr);
                        if (hNul != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hNul);
                        if (hOut != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hOut);
                        if (hErr != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hErr);
                    }
                }

                // Wait up to 25 seconds for the newly spawned process to answer /health
                int foreignPidSeen = 0;
                Stopwatch sw = Stopwatch.StartNew();
                while (sw.ElapsedMilliseconds < 25000)
                {
                    if (hProcess != IntPtr.Zero && NativeMethods.WaitForSingleObject(hProcess, 0) == NativeMethods.WAIT_OBJECT_0)
                    {
                        uint exitCode = 0;
                        NativeMethods.GetExitCodeProcess(hProcess, out exitCode);
                        if (foreignPidSeen > 0)
                        {
                            errorMsg = string.Format("端口 {0} 仍被旧进程 (PID {1}) 占用，新网关进程 (PID {2}) 退出（退出码 {3}）。请先停止旧进程后重试。",
                                Port, foreignPidSeen, spawnedPid, exitCode);
                        }
                        else
                        {
                            errorMsg = "网关进程启动后提前退出（退出码 " + exitCode + "）。请查看 logs\\gateway.err.log。";
                        }
                        return false;
                    }

                    HealthSnapshot h = ProbeHealth(800);
                    if (h.Online)
                    {
                        if (spawnedPid <= 0 || h.Pid <= 0 || h.Pid == spawnedPid)
                        {
                            return true;
                        }
                        foreignPidSeen = h.Pid;
                    }

                    lock (_sync)
                    {
                        if (_ownedProc != null && _ownedProc.HasExited)
                        {
                            errorMsg = "网关进程启动后提前退出（退出码 " + _ownedProc.ExitCode + "）。请查看 logs\\gateway.err.log。";
                            return false;
                        }
                    }
                    Thread.Sleep(250);
                }

                if (foreignPidSeen > 0)
                {
                    errorMsg = string.Format("端口 {0} 仍被旧进程 (PID {1}) 占用，未能切换到新网关进程 (PID {2})。", Port, foreignPidSeen, spawnedPid);
                }
                else
                {
                    errorMsg = "等待网关就绪超时（25 秒），请查看 logs\\gateway.log 与 logs\\gateway.err.log。";
                }
                return false;
            }
            finally
            {
                if (hProcess != IntPtr.Zero) NativeMethods.CloseHandle(hProcess);
            }
        }

        public void StopGateway()
        {
            _opLock.Wait();
            try
            {
                StopGatewayCore();
            }
            finally
            {
                _opLock.Release();
            }
        }

        private void StopGatewayCore()
        {
            _userStopped = true;
            HashSet<int> targets = new HashSet<int>();
            lock (_sync)
            {
                if (_ownedProc != null)
                {
                    try
                    {
                        if (!_ownedProc.HasExited) targets.Add(_ownedProc.Id);
                    }
                    catch { }
                    try { _ownedProc.Dispose(); } catch { }
                    _ownedProc = null;
                }
            }

            int filePid = ReadPidFile();
            if (filePid > 0) targets.Add(filePid);
            if (_knownPid > 0) targets.Add(_knownPid);

            // Also locate any python process running this repo's qoder_proxy.py on this port
            foreach (int p in FindRepoGatewayPids())
            {
                targets.Add(p);
            }

            foreach (int pid in targets)
            {
                if (IsVerifiedGatewayProcess(pid))
                {
                    try
                    {
                        using (Process proc = Process.GetProcessById(pid))
                        {
                            bool exited = false;
                            // Try graceful stop first (CTRL_BREAK_EVENT -> Python SIGBREAK -> server_close + atexit)
                            if (TrySendGracefulBreak(pid))
                            {
                                try { exited = proc.WaitForExit(3000); }
                                catch { exited = true; }
                            }
                            if (!exited)
                            {
                                try
                                {
                                    if (!proc.HasExited)
                                    {
                                        proc.Kill();
                                        proc.WaitForExit(3000);
                                    }
                                }
                                catch { }
                            }
                        }
                    }
                    catch { }
                }
            }
            // Clean up stale PID file if it still points to a stopped target PID
            try
            {
                int remainingPid = ReadPidFile();
                if (remainingPid > 0 && targets.Contains(remainingPid) && File.Exists(_pidFile))
                {
                    File.Delete(_pidFile);
                }
            }
            catch { }
            _knownPid = 0;
        }

        private static bool TrySendGracefulBreak(int pid)
        {
            if (pid <= 0) return false;
            bool attached = false;
            try
            {
                NativeMethods.FreeConsole();
                if (!NativeMethods.AttachConsole((uint)pid)) return false;
                attached = true;
                NativeMethods.SetConsoleCtrlHandler(IntPtr.Zero, true);
                return NativeMethods.GenerateConsoleCtrlEvent(NativeMethods.CTRL_BREAK_EVENT, (uint)pid);
            }
            catch
            {
                return false;
            }
            finally
            {
                if (attached)
                {
                    try { NativeMethods.FreeConsole(); } catch { }
                    try { NativeMethods.SetConsoleCtrlHandler(IntPtr.Zero, false); } catch { }
                }
            }
        }

        public bool RestartGateway(out string errorMsg)
        {
            _opLock.Wait();
            try
            {
                StopGatewayCore();
                Thread.Sleep(350);
                return StartFreshCore(out errorMsg);
            }
            finally
            {
                _opLock.Release();
            }
        }

        private List<int> FindRepoGatewayPids()
        {
            List<int> list = new List<int>();
            try
            {
                string query = "SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name LIKE 'python%'";
                using (ManagementObjectSearcher searcher = new ManagementObjectSearcher(query))
                using (ManagementObjectCollection results = searcher.Get())
                {
                    foreach (ManagementObject obj in results)
                    {
                        string cmd = Convert.ToString(obj["CommandLine"] ?? "");
                        if (MatchesThisGatewayCommand(cmd))
                        {
                            int pid = Convert.ToInt32(obj["ProcessId"]);
                            if (pid > 0) list.Add(pid);
                        }
                    }
                }
            }
            catch { }
            return list;
        }

        private bool IsVerifiedGatewayProcess(int pid)
        {
            if (pid <= 0) return false;
            try
            {
                string query = string.Format("SELECT CommandLine FROM Win32_Process WHERE ProcessId = {0}", pid);
                using (ManagementObjectSearcher searcher = new ManagementObjectSearcher(query))
                using (ManagementObjectCollection results = searcher.Get())
                {
                    foreach (ManagementObject obj in results)
                    {
                        string cmd = Convert.ToString(obj["CommandLine"] ?? "");
                        if (MatchesThisGatewayCommand(cmd)) return true;
                    }
                }
            }
            catch { }
            return false;
        }

        private bool MatchesThisGatewayCommand(string cmd)
        {
            return MatchesGatewayCommand(cmd, _repoDir, Port);
        }

        internal static bool MatchesGatewayCommand(string cmd, string repoDir, int port)
        {
            if (string.IsNullOrEmpty(cmd) || string.IsNullOrEmpty(repoDir)) return false;
            string low = cmd.ToLowerInvariant();
            if (!low.Contains("qoder_proxy.py")) return false;

            // Require exact repo directory boundary match so another repo on the
            // same port is never killed across directories.
            string repoNorm;
            try { repoNorm = Path.GetFullPath(repoDir); }
            catch { repoNorm = repoDir; }
            string repoLow = repoNorm.TrimEnd('\\', '/').ToLowerInvariant();
            if (!ContainsPathWithBoundary(low, repoLow)) return false;

            // If --port is explicitly present in command line, it must also match this port.
            int idx = low.IndexOf("--port", StringComparison.Ordinal);
            if (idx >= 0)
            {
                int after = idx + 6;
                while (after < low.Length && (low[after] == ' ' || low[after] == '\t' || low[after] == '=' || low[after] == '"'))
                {
                    after++;
                }
                int end = after;
                while (end < low.Length && char.IsDigit(low[end])) end++;
                if (end > after)
                {
                    int parsedPort;
                    if (int.TryParse(low.Substring(after, end - after), out parsedPort) && parsedPort != port)
                    {
                        return false;
                    }
                }
            }
            return true;
        }

        private static bool ContainsPathWithBoundary(string haystack, string needle)
        {
            if (string.IsNullOrEmpty(haystack) || string.IsNullOrEmpty(needle)) return false;
            int start = 0;
            while (start < haystack.Length)
            {
                int pos = haystack.IndexOf(needle, start, StringComparison.Ordinal);
                if (pos < 0) return false;
                bool leftOk = (pos == 0) || haystack[pos - 1] == '"' || haystack[pos - 1] == '\'' || char.IsWhiteSpace(haystack[pos - 1]) || haystack[pos - 1] == '=';
                int after = pos + needle.Length;
                bool rightOk = (after >= haystack.Length) || haystack[after] == '\\' || haystack[after] == '/' || haystack[after] == '"' || haystack[after] == '\'' || char.IsWhiteSpace(haystack[after]);
                if (leftOk && rightOk) return true;
                start = pos + 1;
            }
            return false;
        }

        private static void SetEnvDefault(Dictionary<string, string> envMap, string key, string value)
        {
            if (!envMap.ContainsKey(key) || string.IsNullOrEmpty(envMap[key]))
            {
                envMap[key] = value;
            }
        }

        private static void RotateLogIfLarge(string path, long maxBytes)
        {
            try
            {
                if (!File.Exists(path)) return;
                FileInfo fi = new FileInfo(path);
                if (fi.Length > maxBytes)
                {
                    string bak = path + ".old";
                    if (File.Exists(bak)) File.Delete(bak);
                    File.Move(path, bak);
                }
            }
            catch { }
        }
    }

    internal static class AutoStartHelper
    {
        private const string RunSubKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string ValueName = "qoder2api";
        private const string LegacyValueName = "QoderManager";

        public static bool IsEnabled()
        {
            try
            {
                using (RegistryKey rk = Registry.CurrentUser.OpenSubKey(RunSubKey, false))
                {
                    if (rk == null) return false;
                    object val = rk.GetValue(ValueName);
                    return val != null && !string.IsNullOrWhiteSpace(Convert.ToString(val));
                }
            }
            catch { return false; }
        }

        public static void SetEnabled(bool enable, string exePath)
        {
            using (RegistryKey rk = Registry.CurrentUser.OpenSubKey(RunSubKey, true))
            {
                if (rk == null) return;
                rk.DeleteValue(LegacyValueName, false);
                if (enable)
                {
                    rk.SetValue(ValueName, string.Format("\"{0}\" --tray", exePath));
                }
                else
                {
                    rk.DeleteValue(ValueName, false);
                }
            }
        }
    }

    internal sealed class MainWindow : Form
    {
        private readonly string _repoDir;
        private readonly string _runtimeDir;
        private readonly string _prefsPath;
        private readonly DesktopPrefs _prefs;
        private readonly GatewaySupervisor _gateway;
        private readonly bool _startInTray;
        private readonly EventWaitHandle _showEvent;

        private NotifyIcon _trayIcon;
        private ToolStripMenuItem _miStatus;
        private ToolStripMenuItem _miModeDirect;
        private ToolStripMenuItem _miModeSystem;
        private ToolStripMenuItem _miToggleGateway;
        private ToolStripMenuItem _miAutoStart;

        private Panel _splashPanel;
        private Label _splashTitle;
        private Label _splashDetail;
        private Button _splashRetryBtn;
        private Button _splashLogsBtn;

        private WebView2 _webView;
        private bool _webViewReady;
        private bool _webViewInitInProgress;
        private int _webViewGen;
        private bool _gatewayBooted;
        private string _lastPanelUrl;
        private bool _allowExit;
        private bool _stopGatewayOnExit;
        private System.Windows.Forms.Timer _healthTimer;
        private System.Windows.Forms.Timer _trayReleaseTimer;
        private bool _pollingHealth;
        private volatile bool _disposingApp;

        private const int TrayWebViewReleaseDelayMs = 5000;

        // Native-feel CSS & drag guard injected into WebView2 documents:
        // keeps all data/logs/inputs selectable while preventing accidental link/image ghost-drags and overscroll bounce.
        private const string NativeFeelInitScript =
            "(function(){" +
            "if(window.__qoder2apiNativePolish)return;window.__qoder2apiNativePolish=1;" +
            "var st=document.createElement('style');" +
            "st.textContent='html,body{overscroll-behavior:none;}img,a{-webkit-user-drag:none;user-drag:none;}button,nav,[role=\"tab\"],[role=\"tablist\"]{user-select:none;-webkit-user-select:none;}';" +
            "document.addEventListener('DOMContentLoaded',function(){if(document.head)document.head.appendChild(st);},{once:true});" +
            "if(document.head)document.head.appendChild(st);" +
            "document.addEventListener('dragstart',function(e){var t=e.target;if(t&&(t.tagName==='IMG'||t.tagName==='A')&&t.getAttribute('draggable')!=='true'){e.preventDefault();}},true);" +
            "document.addEventListener('keydown',function(e){" +
            "if(e.key==='F5'){e.preventDefault();window.location.reload();}" +
            "});" +
            "})();";

        public MainWindow(string repoDir, string runtimeDir, DesktopPrefs prefs, string prefsPath, int effectivePort, bool startInTray, EventWaitHandle showEvent)
        {
            _repoDir = repoDir;
            _runtimeDir = runtimeDir;
            _prefs = prefs;
            _prefsPath = prefsPath;
            _startInTray = startInTray;
            _showEvent = showEvent;
            _gateway = new GatewaySupervisor(repoDir, effectivePort > 0 ? effectivePort : prefs.Port, prefs.NetworkMode);

            Icon appIcon = LoadAppIcon();
            this.Icon = appIcon;
            this.Text = "qoder2api";
            this.BackColor = Color.FromArgb(9, 9, 11);
            this.ForeColor = Color.FromArgb(235, 238, 245);
            this.MinimumSize = new Size(960, 620);
            this.StartPosition = FormStartPosition.Manual;
            ApplySavedWindowBounds();

            BuildSplashOverlay();
            BuildTrayIcon(appIcon);

            _trayReleaseTimer = new System.Windows.Forms.Timer();
            _trayReleaseTimer.Interval = TrayWebViewReleaseDelayMs;
            _trayReleaseTimer.Tick += delegate
            {
                _trayReleaseTimer.Stop();
                if (!_disposingApp && !this.Visible)
                {
                    ReleaseWebViewForTray();
                }
            };

            this.HandleCreated += delegate { NativeMethods.ApplyDarkTitleBar(this.Handle); };
            this.Shown += OnWindowShown;
            this.FormClosing += OnWindowClosing;
            this.FormClosed += OnWindowClosed;

            StartShowEventWatcher();
        }

        private Icon LoadAppIcon()
        {
            try
            {
                Icon extracted = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (extracted != null) return extracted;
            }
            catch { }
            return SystemIcons.Application;
        }

        private void ApplySavedWindowBounds()
        {
            Rectangle area = Screen.PrimaryScreen.WorkingArea;
            int w = Math.Min(_prefs.WindowWidth, Math.Max(960, (int)(area.Width * 0.92)));
            int h = Math.Min(_prefs.WindowHeight, Math.Max(620, (int)(area.Height * 0.92)));
            this.Size = new Size(w, h);

            if (_prefs.WindowX >= area.Left - 50 && _prefs.WindowY >= area.Top - 50 &&
                _prefs.WindowX < area.Right - 100 && _prefs.WindowY < area.Bottom - 100)
            {
                this.Location = new Point(_prefs.WindowX, _prefs.WindowY);
            }
            else
            {
                this.Location = new Point(
                    area.Left + (area.Width - w) / 2,
                    area.Top + (area.Height - h) / 2
                );
            }

            if (_prefs.Maximized)
            {
                this.WindowState = FormWindowState.Maximized;
            }
        }

        private void SaveWindowBounds()
        {
            try
            {
                _prefs.Maximized = (this.WindowState == FormWindowState.Maximized);
                Rectangle bounds = (this.WindowState == FormWindowState.Normal) ? this.Bounds : this.RestoreBounds;
                if (bounds.Width >= 800 && bounds.Height >= 560)
                {
                    _prefs.WindowWidth = bounds.Width;
                    _prefs.WindowHeight = bounds.Height;
                    _prefs.WindowX = bounds.X;
                    _prefs.WindowY = bounds.Y;
                }
                _prefs.Save(_prefsPath);
            }
            catch { }
        }

        private void BuildSplashOverlay()
        {
            _splashPanel = new Panel();
            _splashPanel.Dock = DockStyle.Fill;
            _splashPanel.BackColor = Color.FromArgb(9, 9, 11);

            TableLayoutPanel center = new TableLayoutPanel();
            center.Dock = DockStyle.Fill;
            center.ColumnCount = 1;
            center.RowCount = 4;
            center.RowStyles.Add(new RowStyle(SizeType.Percent, 42F));
            center.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            center.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            center.RowStyles.Add(new RowStyle(SizeType.Percent, 58F));

            _splashTitle = new Label();
            _splashTitle.Text = "qoder2api";
            _splashTitle.Font = new Font("Microsoft YaHei UI", 18F, FontStyle.Bold);
            _splashTitle.ForeColor = Color.White;
            _splashTitle.AutoSize = true;
            _splashTitle.Anchor = AnchorStyles.None;
            _splashTitle.Margin = new Padding(0, 0, 0, 10);

            _splashDetail = new Label();
            _splashDetail.Text = "正在连接 / 启动 qoder2api 本地网关…";
            _splashDetail.Font = new Font("Microsoft YaHei UI", 10F, FontStyle.Regular);
            _splashDetail.ForeColor = Color.FromArgb(160, 168, 184);
            _splashDetail.AutoSize = true;
            _splashDetail.MaximumSize = new Size(640, 0);
            _splashDetail.TextAlign = ContentAlignment.MiddleCenter;
            _splashDetail.Anchor = AnchorStyles.None;
            _splashDetail.Margin = new Padding(12, 0, 12, 16);

            FlowLayoutPanel btnRow = new FlowLayoutPanel();
            btnRow.AutoSize = true;
            btnRow.Anchor = AnchorStyles.Top;
            btnRow.WrapContents = false;

            _splashRetryBtn = new Button();
            _splashRetryBtn.Text = "重试启动";
            _splashRetryBtn.FlatStyle = FlatStyle.Flat;
            _splashRetryBtn.BackColor = Color.FromArgb(37, 99, 235);
            _splashRetryBtn.ForeColor = Color.White;
            _splashRetryBtn.FlatAppearance.BorderSize = 0;
            _splashRetryBtn.Font = new Font("Microsoft YaHei UI", 9.5F);
            _splashRetryBtn.Size = new Size(104, 34);
            _splashRetryBtn.Visible = false;
            _splashRetryBtn.Click += delegate { BeginStartupSequence(); };

            _splashLogsBtn = new Button();
            _splashLogsBtn.Text = "打开日志目录";
            _splashLogsBtn.FlatStyle = FlatStyle.Flat;
            _splashLogsBtn.BackColor = Color.FromArgb(30, 33, 42);
            _splashLogsBtn.ForeColor = Color.FromArgb(220, 224, 234);
            _splashLogsBtn.FlatAppearance.BorderColor = Color.FromArgb(55, 60, 76);
            _splashLogsBtn.Font = new Font("Microsoft YaHei UI", 9.5F);
            _splashLogsBtn.Size = new Size(116, 34);
            _splashLogsBtn.Visible = false;
            _splashLogsBtn.Click += delegate { OpenFolder(_gateway.LogsDir); };

            btnRow.Controls.Add(_splashRetryBtn);
            btnRow.Controls.Add(_splashLogsBtn);

            center.Controls.Add(_splashTitle, 0, 1);
            center.Controls.Add(_splashDetail, 0, 2);
            center.Controls.Add(btnRow, 0, 3);
            _splashPanel.Controls.Add(center);
            this.Controls.Add(_splashPanel);
        }

        private void BuildTrayIcon(Icon appIcon)
        {
            ContextMenuStrip menu = new ContextMenuStrip();

            ToolStripMenuItem miOpen = new ToolStripMenuItem("打开 qoder2api");
            miOpen.Font = new Font(miOpen.Font, FontStyle.Bold);
            miOpen.Click += delegate { RestoreFromTray(); };
            menu.Items.Add(miOpen);

            _miStatus = new ToolStripMenuItem("状态：检测中…");
            _miStatus.Enabled = false;
            menu.Items.Add(_miStatus);

            menu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem miBrowser = new ToolStripMenuItem("在浏览器中打开面板");
            miBrowser.Click += delegate { OpenUrlInBrowser(_gateway.BaseUrl + "/"); };
            menu.Items.Add(miBrowser);

            ToolStripMenuItem miReload = new ToolStripMenuItem("刷新界面");
            miReload.Click += delegate
            {
                if (!this.Visible)
                {
                    RestoreFromTray();
                }
                else if (_webView != null && _webViewReady)
                {
                    _webView.Reload();
                }
                else
                {
                    BeginStartupSequence();
                }
            };
            menu.Items.Add(miReload);

            menu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem miNet = new ToolStripMenuItem("网络模式");
            _miModeDirect = new ToolStripMenuItem("直连模式（推荐，不走系统代理）");
            _miModeDirect.Checked = (_prefs.NetworkMode == "direct");
            _miModeDirect.Click += delegate { SwitchNetworkMode("direct"); };

            _miModeSystem = new ToolStripMenuItem("跟随系统代理（HTTP/HTTPS Proxy）");
            _miModeSystem.Checked = (_prefs.NetworkMode == "system");
            _miModeSystem.Click += delegate { SwitchNetworkMode("system"); };

            miNet.DropDownItems.Add(_miModeDirect);
            miNet.DropDownItems.Add(_miModeSystem);
            menu.Items.Add(miNet);

            ToolStripMenuItem miRestart = new ToolStripMenuItem("重启网关服务");
            miRestart.Click += delegate { RestartGatewayAsync("正在重启本地网关…"); };
            menu.Items.Add(miRestart);

            _miToggleGateway = new ToolStripMenuItem("停止网关服务");
            _miToggleGateway.Click += delegate { ToggleGatewayRunning(); };
            menu.Items.Add(_miToggleGateway);

            menu.Items.Add(new ToolStripSeparator());

            _miAutoStart = new ToolStripMenuItem("开机自动启动（静默托盘）");
            _miAutoStart.Checked = AutoStartHelper.IsEnabled();
            _miAutoStart.Click += delegate
            {
                try
                {
                    bool next = !_miAutoStart.Checked;
                    AutoStartHelper.SetEnabled(next, Application.ExecutablePath);
                    _miAutoStart.Checked = AutoStartHelper.IsEnabled();
                    ShowTrayBalloon("qoder2api", next ? "已开启开机自启（启动后将静默驻留托盘）。" : "已关闭开机自启。");
                }
                catch (Exception ex)
                {
                    MessageBox.Show("设置开机自启失败：" + ex.Message, "qoder2api", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            };
            menu.Items.Add(_miAutoStart);

            ToolStripMenuItem miOpenLogs = new ToolStripMenuItem("打开日志目录");
            miOpenLogs.Click += delegate { OpenFolder(_gateway.LogsDir); };
            menu.Items.Add(miOpenLogs);

            ToolStripMenuItem miOpenRepo = new ToolStripMenuItem("打开项目目录");
            miOpenRepo.Click += delegate { OpenFolder(_repoDir); };
            menu.Items.Add(miOpenRepo);

            menu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem miExitUiOnly = new ToolStripMenuItem("仅退出桌面端（保留后台网关）");
            miExitUiOnly.Click += delegate { ExitApp(false); };
            menu.Items.Add(miExitUiOnly);

            ToolStripMenuItem miExitAll = new ToolStripMenuItem("完全退出（停止网关并退出）");
            miExitAll.Click += delegate { ExitApp(true); };
            menu.Items.Add(miExitAll);

            _trayIcon = new NotifyIcon();
            _trayIcon.Icon = appIcon;
            _trayIcon.Text = "qoder2api";
            _trayIcon.ContextMenuStrip = menu;
            _trayIcon.Visible = true;
            _trayIcon.MouseClick += delegate(object s, MouseEventArgs me)
            {
                if (me.Button == MouseButtons.Left) RestoreFromTray();
            };
            _trayIcon.DoubleClick += delegate { RestoreFromTray(); };
        }

        private void OnWindowShown(object sender, EventArgs e)
        {
            NativeMethods.ApplyDarkTitleBar(this.Handle);

            if (_startInTray)
            {
                this.Hide();
            }
            else
            {
                NativeMethods.ShowWindow(this.Handle, NativeMethods.SW_SHOWNORMAL);
                this.Activate();
            }

            BeginStartupSequence();

            _healthTimer = new System.Windows.Forms.Timer();
            _healthTimer.Interval = 5000;
            _healthTimer.Tick += delegate { PollHealthAsync(); };
            _healthTimer.Start();
        }

        private void BeginStartupSequence()
        {
            SetSplash("正在连接 / 启动 qoder2api 本地网关…", false);
            Task.Factory.StartNew(delegate
            {
                string err;
                bool ok = _gateway.EnsureRunning(out err);
                SafeUi(delegate
                {
                    if (!ok)
                    {
                        _gatewayBooted = false;
                        SetSplash("网关启动失败：" + err, true);
                        UpdateHealthUi(new HealthSnapshot { Online = false, Error = err });
                        return;
                    }
                    _gatewayBooted = true;
                    PollHealthAsync();
                    // Lazy WebView2 init: stay zero-WebView2 when started silently in tray (--tray)
                    if (this.Visible)
                    {
                        InitOrNavigateWebView();
                    }
                    else
                    {
                        NativeMethods.TrimProcessMemory();
                    }
                });
            });
        }

        private string GetTargetPanelUrl()
        {
            if (!string.IsNullOrEmpty(_lastPanelUrl) && IsLocalGatewayUri(_lastPanelUrl, _gateway.Port))
            {
                return _lastPanelUrl;
            }
            return _gateway.BaseUrl + "/";
        }

        private void SnapshotCurrentPanelUrl()
        {
            try
            {
                if (_webView != null && _webViewReady && _webView.CoreWebView2 != null)
                {
                    string cur = _webView.CoreWebView2.Source ?? "";
                    if (IsLocalGatewayUri(cur, _gateway.Port))
                    {
                        _lastPanelUrl = cur;
                    }
                }
            }
            catch { }
        }

        private void ReleaseWebViewForTray()
        {
            if (_disposingApp) return;
            SnapshotCurrentPanelUrl();
            _webViewGen++;
            _webViewReady = false;
            _webViewInitInProgress = false;

            if (_webView != null)
            {
                WebView2 old = _webView;
                _webView = null;
                try
                {
                    if (old.CoreWebView2 != null)
                    {
                        old.CoreWebView2.NavigationStarting -= OnNavigationStarting;
                        old.CoreWebView2.FrameNavigationStarting -= OnFrameNavigationStarting;
                        old.CoreWebView2.NewWindowRequested -= OnNewWindowRequested;
                        old.CoreWebView2.ContextMenuRequested -= OnContextMenuRequested;
                        old.CoreWebView2.SourceChanged -= OnSourceChanged;
                    }
                }
                catch { }
                try { this.Controls.Remove(old); } catch { }
                try { old.Dispose(); } catch { }
            }

            SetSplash("正在恢复桌面界面…", false);
            NativeMethods.TrimProcessMemory();
        }

        private void InitOrNavigateWebView()
        {
            if (_disposingApp || !this.Visible) return;

            if (_webView != null && _webViewReady)
            {
                HideSplash();
                return;
            }
            if (_webViewInitInProgress)
            {
                return;
            }

            _webViewInitInProgress = true;
            int myGen = ++_webViewGen;
            SetSplash("正在加载桌面界面…", false);

            try
            {
                if (_webView == null)
                {
                    _webView = new WebView2();
                    _webView.Dock = DockStyle.Fill;
                    _webView.DefaultBackgroundColor = Color.FromArgb(9, 9, 11);
                    _webView.Visible = false;
                    this.Controls.Add(_webView);
                }

                // Store WebView2 profile/cookies outside logs\ so zipping logs\ for bug reports never leaks panel sessions.
                string userDataDir = Path.Combine(_repoDir, "desktop-data", "webview2");
                if (!Directory.Exists(userDataDir)) Directory.CreateDirectory(userDataDir);

                if (Directory.Exists(_runtimeDir))
                {
                    try { CoreWebView2Environment.SetLoaderDllFolderPath(_runtimeDir); }
                    catch { }
                }

                WebView2 targetControl = _webView;
                TaskScheduler uiScheduler = TaskScheduler.FromCurrentSynchronizationContext();
                CoreWebView2Environment.CreateAsync(null, userDataDir, null)
                    .ContinueWith(delegate(Task<CoreWebView2Environment> envTask)
                    {
                        if (_disposingApp || myGen != _webViewGen || _webView != targetControl || !this.Visible)
                        {
                            _webViewInitInProgress = false;
                            return;
                        }
                        if (envTask.IsFaulted || envTask.Result == null)
                        {
                            _webViewInitInProgress = false;
                            string msg = envTask.Exception != null ? envTask.Exception.GetBaseException().Message : "WebView2 Runtime 不可用";
                            SetSplash("初始化 WebView2 失败：" + msg + "\n可右键托盘选择「在浏览器中打开面板」。", true);
                            return;
                        }

                        targetControl.EnsureCoreWebView2Async(envTask.Result)
                            .ContinueWith(delegate(Task initTask)
                            {
                                if (_disposingApp || myGen != _webViewGen || _webView != targetControl || !this.Visible)
                                {
                                    _webViewInitInProgress = false;
                                    return;
                                }
                                if (initTask.IsFaulted || targetControl.CoreWebView2 == null)
                                {
                                    _webViewInitInProgress = false;
                                    string msg = initTask.Exception != null ? initTask.Exception.GetBaseException().Message : "WebView2 初始化失败";
                                    SetSplash("加载桌面视图失败：" + msg, true);
                                    return;
                                }

                                CoreWebView2 core = targetControl.CoreWebView2;
                                bool allowDevTools = Program.DevToolsEnabled;
                                core.Settings.IsStatusBarEnabled = false;
                                core.Settings.AreDefaultContextMenusEnabled = true;
                                core.Settings.AreDevToolsEnabled = allowDevTools;
                                core.Settings.IsZoomControlEnabled = false;
                                core.Settings.IsPinchZoomEnabled = false;
                                core.Settings.IsSwipeNavigationEnabled = false;
                                core.Settings.AreBrowserAcceleratorKeysEnabled = allowDevTools;

                                try { core.AddScriptToExecuteOnDocumentCreatedAsync(NativeFeelInitScript); }
                                catch { }

                                core.NavigationStarting += OnNavigationStarting;
                                core.FrameNavigationStarting += OnFrameNavigationStarting;
                                core.NewWindowRequested += OnNewWindowRequested;
                                core.ContextMenuRequested += OnContextMenuRequested;
                                core.SourceChanged += OnSourceChanged;
                                core.NavigationCompleted += delegate(object s, CoreWebView2NavigationCompletedEventArgs args)
                                {
                                    if (myGen != _webViewGen) return;
                                    SnapshotCurrentPanelUrl();
                                    HideSplash();
                                };

                                _webViewInitInProgress = false;
                                _webViewReady = true;
                                targetControl.Visible = true;
                                targetControl.BringToFront();
                                targetControl.Source = new Uri(GetTargetPanelUrl());
                            }, uiScheduler);
                    }, uiScheduler);
            }
            catch (Exception ex)
            {
                _webViewInitInProgress = false;
                SetSplash("WebView2 初始化异常：" + ex.Message, true);
            }
        }

        private void OnSourceChanged(object sender, CoreWebView2SourceChangedEventArgs e)
        {
            SnapshotCurrentPanelUrl();
        }

        private void OnContextMenuRequested(object sender, CoreWebView2ContextMenuRequestedEventArgs e)
        {
            if (Program.DevToolsEnabled) return;
            try
            {
                CoreWebView2ContextMenuTarget target = e.ContextMenuTarget;
                if (target == null || (!target.IsEditable && !target.HasSelection))
                {
                    e.Handled = true;
                    return;
                }

                // Keep only native text editing actions; strip browser-only actions (Inspect, View Source, Print, Save As, etc.)
                IList<CoreWebView2ContextMenuItem> items = e.MenuItems;
                for (int i = items.Count - 1; i >= 0; i--)
                {
                    CoreWebView2ContextMenuItem item = items[i];
                    string name = (item.Name ?? "").ToLowerInvariant();
                    bool keep = (name == "cut" || name == "copy" || name == "paste" ||
                                 name == "selectall" || name == "undo" || name == "redo" || name == "delete");
                    if (!keep)
                    {
                        items.RemoveAt(i);
                    }
                }
                if (items.Count == 0)
                {
                    e.Handled = true;
                }
            }
            catch
            {
                e.Handled = true;
            }
        }

        internal static bool IsLocalGatewayUri(string uri, int port)
        {
            if (string.IsNullOrWhiteSpace(uri)) return false;
            string trimmed = uri.Trim();
            if (trimmed.Equals("about:blank", StringComparison.OrdinalIgnoreCase)) return true;
            Uri parsed;
            if (!Uri.TryCreate(trimmed, UriKind.Absolute, out parsed)) return false;
            if (!parsed.Scheme.Equals("http", StringComparison.OrdinalIgnoreCase)) return false;
            if (parsed.Port != port) return false;
            string host = (parsed.Host ?? "").ToLowerInvariant();
            return host == "127.0.0.1" || host == "localhost" || host == "::1" || host == "[::1]";
        }

        private void OnNavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
        {
            string uri = e.Uri ?? "";
            if (string.IsNullOrEmpty(uri) || IsLocalGatewayUri(uri, _gateway.Port))
            {
                return;
            }
            // Block same-frame navigation away from local gateway; open validated http(s) URL externally
            e.Cancel = true;
            OpenUrlInBrowser(uri);
        }

        private void OnFrameNavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
        {
            string uri = e.Uri ?? "";
            if (string.IsNullOrEmpty(uri) || IsLocalGatewayUri(uri, _gateway.Port))
            {
                return;
            }
            e.Cancel = true;
        }

        private void OnNewWindowRequested(object sender, CoreWebView2NewWindowRequestedEventArgs e)
        {
            // Always handle popups so WebView2 never opens an unmanaged window with DevTools/unrestricted navigation.
            e.Handled = true;
            string uri = (e.Uri ?? "").Trim();
            if (string.IsNullOrEmpty(uri) || uri.Equals("about:blank", StringComparison.OrdinalIgnoreCase))
            {
                return;
            }

            if (IsLocalGatewayUri(uri, _gateway.Port))
            {
                if (_webView != null && _webViewReady)
                {
                    try { _webView.Source = new Uri(uri); } catch { }
                }
                return;
            }

            // External links (OAuth authorization, GitHub, docs) open in default system browser
            OpenUrlInBrowser(uri);
        }

        private void SwitchNetworkMode(string mode)
        {
            if (_prefs.NetworkMode == mode) return;
            _prefs.NetworkMode = mode;
            _prefs.Save(_prefsPath);
            _gateway.SetNetworkMode(mode);
            _miModeDirect.Checked = (mode == "direct");
            _miModeSystem.Checked = (mode == "system");

            string label = (mode == "direct") ? "直连模式" : "跟随系统代理";
            RestartGatewayAsync("正在切换至「" + label + "」并重启网关…");
        }

        private void RestartGatewayAsync(string message)
        {
            SetSplash(message, false);
            ShowTrayBalloon("qoder2api", message);
            Task.Factory.StartNew(delegate
            {
                string err;
                bool ok = _gateway.RestartGateway(out err);
                SafeUi(delegate
                {
                    if (!ok)
                    {
                        SetSplash("网关重启失败：" + err, true);
                        ShowTrayBalloon("qoder2api", "网关重启失败：" + err);
                        return;
                    }
                    _gatewayBooted = true;
                    PollHealthAsync();
                    if (this.Visible)
                    {
                        if (_webView != null && _webViewReady)
                        {
                            _webView.Reload();
                            HideSplash();
                        }
                        else
                        {
                            InitOrNavigateWebView();
                        }
                    }
                    ShowTrayBalloon("qoder2api", "本地网关已重新就绪（" + (_prefs.NetworkMode == "direct" ? "直连模式" : "系统代理") + "）。");
                });
            });
        }

        private void ToggleGatewayRunning()
        {
            if (_miToggleGateway.Text.StartsWith("停止"))
            {
                Task.Factory.StartNew(delegate
                {
                    _gateway.StopGateway();
                    SafeUi(delegate
                    {
                        UpdateHealthUi(new HealthSnapshot { Online = false });
                        ShowTrayBalloon("qoder2api", "网关服务已停止。");
                    });
                });
            }
            else
            {
                BeginStartupSequence();
            }
        }

        private void PollHealthAsync()
        {
            if (_pollingHealth || _disposingApp) return;
            _pollingHealth = true;
            Task.Factory.StartNew(delegate
            {
                try
                {
                    HealthSnapshot snap = _gateway.ProbeHealth(2000);
                    SafeUi(delegate { UpdateHealthUi(snap); });
                }
                finally
                {
                    _pollingHealth = false;
                }
            });
        }

        private void UpdateHealthUi(HealthSnapshot snap)
        {
            if (_disposingApp || _trayIcon == null) return;
            string modeLabel = snap.Online
                ? (snap.ProxyEnabled ? "代理模式" : "直连模式")
                : (_prefs.NetworkMode == "direct" ? "直连模式" : "代理模式");

            if (snap.Online)
            {
                string realmCn = (snap.Realm == "intl") ? "国际版" : "国内版";
                _miStatus.Text = string.Format("状态：运行中 · PID {0} · 账号 {1}/{2} · {3} · {4}",
                    snap.Pid > 0 ? snap.Pid.ToString() : "-", snap.Ready, snap.Accounts, realmCn, modeLabel);
                _miToggleGateway.Text = "停止网关服务";
                SetTrayTooltip(string.Format("qoder2api · 运行中 ({0}/{1} 就绪 · {2})", snap.Ready, snap.Accounts, modeLabel));
            }
            else
            {
                _miStatus.Text = "状态：未运行";
                _miToggleGateway.Text = "启动网关服务";
                SetTrayTooltip("qoder2api · 网关未运行");
            }
        }

        private void SetTrayTooltip(string text)
        {
            if (_trayIcon == null) return;
            if (text.Length > 63) text = text.Substring(0, 62) + "…";
            _trayIcon.Text = text;
        }

        private void SetSplash(string detail, bool showErrorActions)
        {
            if (_splashPanel == null) return;
            _splashDetail.Text = detail;
            _splashRetryBtn.Visible = showErrorActions;
            _splashLogsBtn.Visible = showErrorActions;
            _splashPanel.Visible = true;
            _splashPanel.BringToFront();
        }

        private void HideSplash()
        {
            if (_splashPanel != null) _splashPanel.Visible = false;
            if (_webView != null)
            {
                _webView.Visible = true;
                _webView.BringToFront();
            }
        }

        private void ShowTrayBalloon(string title, string text)
        {
            try
            {
                if (_trayIcon != null && _trayIcon.Visible)
                {
                    _trayIcon.BalloonTipTitle = title;
                    _trayIcon.BalloonTipText = text;
                    _trayIcon.BalloonTipIcon = ToolTipIcon.Info;
                    _trayIcon.ShowBalloonTip(2500);
                }
            }
            catch { }
        }

        private void RestoreFromTray()
        {
            if (_disposingApp) return;
            try { if (_trayReleaseTimer != null) _trayReleaseTimer.Stop(); } catch { }

            if (!this.Visible)
            {
                this.Show();
            }
            if (this.WindowState == FormWindowState.Minimized || NativeMethods.IsIconic(this.Handle))
            {
                NativeMethods.ShowWindow(this.Handle, NativeMethods.SW_RESTORE);
                this.WindowState = _prefs.Maximized ? FormWindowState.Maximized : FormWindowState.Normal;
            }
            NativeMethods.ApplyDarkTitleBar(this.Handle);
            this.Activate();
            NativeMethods.SetForegroundWindow(this.Handle);

            if (_webView == null || !_webViewReady)
            {
                if (_gatewayBooted)
                {
                    InitOrNavigateWebView();
                }
                else
                {
                    BeginStartupSequence();
                }
            }
        }

        private void OnWindowClosing(object sender, FormClosingEventArgs e)
        {
            SaveWindowBounds();
            if (!_allowExit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                SnapshotCurrentPanelUrl();
                this.Hide();
                try
                {
                    if (_trayReleaseTimer != null)
                    {
                        _trayReleaseTimer.Stop();
                        _trayReleaseTimer.Start();
                    }
                }
                catch { }
                if (!_prefs.TrayHintShown)
                {
                    _prefs.TrayHintShown = true;
                    _prefs.Save(_prefsPath);
                    ShowTrayBalloon("qoder2api", "已最小化到系统托盘，后台自动释放界面内存；点击托盘图标可秒速恢复。");
                }
            }
        }

        private void OnWindowClosed(object sender, FormClosedEventArgs e)
        {
            _disposingApp = true;
            try { if (_trayReleaseTimer != null) { _trayReleaseTimer.Stop(); _trayReleaseTimer.Dispose(); } } catch { }
            try { if (_healthTimer != null) { _healthTimer.Stop(); _healthTimer.Dispose(); } } catch { }
            try { if (_webView != null) { _webView.Dispose(); _webView = null; } } catch { }
            try { if (_trayIcon != null) { _trayIcon.Visible = false; _trayIcon.Dispose(); } } catch { }
            if (_stopGatewayOnExit)
            {
                _gateway.StopGateway();
            }
        }

        private void ExitApp(bool stopGateway)
        {
            _allowExit = true;
            _stopGatewayOnExit = stopGateway;
            SaveWindowBounds();
            this.Close();
        }

        private void StartShowEventWatcher()
        {
            if (_showEvent == null) return;
            Thread t = new Thread(delegate()
            {
                while (!_disposingApp)
                {
                    try
                    {
                        if (_showEvent.WaitOne(500))
                        {
                            if (!_disposingApp) SafeUi(RestoreFromTray);
                        }
                    }
                    catch
                    {
                        break;
                    }
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void SafeUi(Action action)
        {
            if (_disposingApp || this.IsDisposed) return;
            try
            {
                if (this.InvokeRequired)
                {
                    this.BeginInvoke(action);
                }
                else
                {
                    action();
                }
            }
            catch { }
        }

        internal static bool IsSafeExternalBrowserUrl(string url)
        {
            if (string.IsNullOrWhiteSpace(url)) return false;
            Uri parsed;
            if (!Uri.TryCreate(url.Trim(), UriKind.Absolute, out parsed)) return false;
            string scheme = (parsed.Scheme ?? "").ToLowerInvariant();
            if (scheme != "http" && scheme != "https") return false;
            return !string.IsNullOrEmpty(parsed.Host);
        }

        private static void OpenUrlInBrowser(string url)
        {
            if (!IsSafeExternalBrowserUrl(url)) return;
            Uri parsed;
            if (!Uri.TryCreate(url.Trim(), UriKind.Absolute, out parsed)) return;
            try
            {
                Process.Start(new ProcessStartInfo(parsed.AbsoluteUri) { UseShellExecute = true });
            }
            catch { }
        }

        private static void OpenFolder(string path)
        {
            try
            {
                if (!Directory.Exists(path)) Directory.CreateDirectory(path);
                Process.Start(new ProcessStartInfo("explorer.exe", "\"" + path + "\"") { UseShellExecute = true });
            }
            catch { }
        }
    }

    internal static class Program
    {
        private static string _runtimeDir = "";
        internal static bool DevToolsEnabled = false;

        internal static string ComputeInstanceScopeHash(string exeDir, int port)
        {
            string normDir;
            try { normDir = Path.GetFullPath(exeDir ?? "").TrimEnd('\\', '/').ToLowerInvariant(); }
            catch { normDir = (exeDir ?? "").Trim().ToLowerInvariant(); }
            string key = normDir + "|" + port.ToString();
            using (SHA256 sha = SHA256.Create())
            {
                byte[] digest = sha.ComputeHash(Encoding.UTF8.GetBytes(key));
                StringBuilder sb = new StringBuilder(16);
                for (int i = 0; i < 8; i++) sb.Append(digest[i].ToString("x2"));
                return sb.ToString();
            }
        }

        internal static bool StartInTray;

        [STAThread]
        private static int Main(string[] args)
        {
            string exeDir = Path.GetDirectoryName(Application.ExecutablePath) ?? Environment.CurrentDirectory;
            _runtimeDir = Path.Combine(exeDir, "desktop-runtime");

            // Configure native & managed WebView2 DLL resolution BEFORE JIT touches WebView2 types
            if (Directory.Exists(_runtimeDir))
            {
                NativeMethods.SetDllDirectory(_runtimeDir);
            }
            AppDomain.CurrentDomain.AssemblyResolve += ResolveRuntimeAssembly;

            bool startInTray = false;
            bool selfTest = false;
            int portOverride = 0;
            string envDevTools = (Environment.GetEnvironmentVariable("QD_DESKTOP_DEVTOOLS") ?? "").Trim().ToLowerInvariant();
            DevToolsEnabled = (envDevTools == "1" || envDevTools == "true" || envDevTools == "on" || envDevTools == "yes");

            for (int i = 0; i < args.Length; i++)
            {
                string a = (args[i] ?? "").Trim().ToLowerInvariant();
                if (a == "--tray" || a == "--silent") startInTray = true;
                else if (a == "--self-test") selfTest = true;
                else if (a == "--devtools" || a == "--debug") DevToolsEnabled = true;
                else if (a == "--port" && i + 1 < args.Length)
                {
                    int p;
                    if (int.TryParse(args[i + 1], out p) && p >= 1024 && p <= 65535) portOverride = p;
                    i++;
                }
            }
            StartInTray = startInTray;

            if (selfTest)
            {
                return RunSelfTest(exeDir, portOverride);
            }

            string prefsPath = Path.Combine(exeDir, "logs", "desktop-prefs.json");
            DesktopPrefs loadedPrefs = DesktopPrefs.Load(prefsPath);
            int effectivePort = portOverride > 0 ? portOverride : loadedPrefs.Port;
            string scopeHash = ComputeInstanceScopeHash(exeDir, effectivePort);
            string mutexName = "Local\\qoder2apiDesktop_v1_" + scopeHash + "_Mutex";
            string showEventName = "Local\\qoder2apiDesktop_v1_" + scopeHash + "_ShowEvent";

            bool createdNew;
            using (Mutex mutex = new Mutex(true, mutexName, out createdNew))
            using (EventWaitHandle showEvent = new EventWaitHandle(false, EventResetMode.AutoReset, showEventName))
            {
                if (!createdNew)
                {
                    // Existing instance is running — signal it to restore and focus its window
                    try { showEvent.Set(); } catch { }
                    return 0;
                }

                return RunDesktopUi(exeDir, _runtimeDir, startInTray, portOverride, showEvent);
            }
        }

        private static Assembly ResolveRuntimeAssembly(object sender, ResolveEventArgs args)
        {
            try
            {
                string simpleName = new AssemblyName(args.Name).Name + ".dll";
                if (!string.IsNullOrEmpty(_runtimeDir))
                {
                    string cand = Path.Combine(_runtimeDir, simpleName);
                    if (File.Exists(cand)) return Assembly.LoadFrom(cand);
                }
            }
            catch { }
            return null;
        }

        private static int RunSelfTest(string repoDir, int portOverride)
        {
            string prefsPath = Path.Combine(repoDir, "logs", "desktop-prefs.json");
            DesktopPrefs prefs = DesktopPrefs.Load(prefsPath);
            if (portOverride > 0) prefs.Port = portOverride;

            GatewaySupervisor sup = new GatewaySupervisor(repoDir, prefs.Port, prefs.NetworkMode);
            string py = sup.FindPythonExecutable();
            string proxyPy = Path.Combine(repoDir, "qoder_proxy.py");
            string webIndex = Path.Combine(repoDir, "web", "out", "index.html");
            string wvCore = Path.Combine(_runtimeDir, "Microsoft.Web.WebView2.Core.dll");
            string wvForms = Path.Combine(_runtimeDir, "Microsoft.Web.WebView2.WinForms.dll");
            string wvLoader = Path.Combine(_runtimeDir, "WebView2Loader.dll");
            HealthSnapshot h = sup.ProbeHealth(2000);

            StringBuilder sb = new StringBuilder();
            sb.AppendLine("qoder2api Self-Test:");
            sb.AppendLine("  RepoDir       : " + repoDir);
            sb.AppendLine("  PythonExe     : " + py);
            sb.AppendLine("  qoder_proxy   : " + File.Exists(proxyPy));
            sb.AppendLine("  web/out/index : " + File.Exists(webIndex));
            sb.AppendLine("  WebView2 DLLs : core=" + File.Exists(wvCore) + " winforms=" + File.Exists(wvForms) + " loader=" + File.Exists(wvLoader));
            sb.AppendLine("  NetworkMode   : " + prefs.NetworkMode);
            sb.AppendLine("  Port          : " + prefs.Port);
            sb.AppendLine("  LiveHealth    : online=" + h.Online + " version=" + h.Version + " ready=" + h.Ready + "/" + h.Accounts + " proxy=" + h.ProxyEnabled);

            // Verify WebView2 managed assembly actually loads via AssemblyResolve
            bool wvLoaded = VerifyWebViewAssemblyLoad();
            sb.AppendLine("  WebView2 Load : " + wvLoaded);

            string reportPath = Path.Combine(repoDir, "logs", "desktop-selftest.txt");
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(reportPath));
                File.WriteAllText(reportPath, sb.ToString(), Encoding.UTF8);
            }
            catch { }

            bool ok = File.Exists(proxyPy) && File.Exists(webIndex) && wvLoaded;
            return ok ? 0 : 1;
        }

        private static bool VerifyWebViewAssemblyLoad()
        {
            try
            {
                Type t = typeof(WebView2);
                return t != null && !string.IsNullOrEmpty(t.FullName);
            }
            catch
            {
                return false;
            }
        }

        private static int RunDesktopUi(string repoDir, string runtimeDir, bool startInTray, int portOverride, EventWaitHandle showEvent)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
            Application.ThreadException += delegate(object s, ThreadExceptionEventArgs e)
            {
                LogFatal(repoDir, e.Exception);
            };
            AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs e)
            {
                LogFatal(repoDir, e.ExceptionObject as Exception);
            };

            string prefsPath = Path.Combine(repoDir, "logs", "desktop-prefs.json");
            DesktopPrefs prefs = DesktopPrefs.Load(prefsPath);
            // Keep CLI --port session-scoped without overwriting the persisted port in desktop-prefs.json.
            int effectivePort = portOverride > 0 ? portOverride : prefs.Port;

            MainWindow form = new MainWindow(repoDir, runtimeDir, prefs, prefsPath, effectivePort, startInTray, showEvent);
            Application.Run(form);
            return 0;
        }

        private static void LogFatal(string repoDir, Exception ex)
        {
            if (ex == null) return;
            try
            {
                string logDir = Path.Combine(repoDir, "logs");
                if (!Directory.Exists(logDir)) Directory.CreateDirectory(logDir);
                string line = string.Format("[{0}] {1}{2}", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss"), ex.ToString(), Environment.NewLine);
                File.AppendAllText(Path.Combine(logDir, "desktop-error.log"), line, Encoding.UTF8);
            }
            catch { }
        }
    }
}

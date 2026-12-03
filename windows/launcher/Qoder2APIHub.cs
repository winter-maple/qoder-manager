using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.IO;
using System.Management;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Qoder2API Hub")]
[assembly: AssemblyDescription("Qoder2API Hub Windows Desktop Tray Controller")]
[assembly: AssemblyProduct("Qoder2API Hub")]
[assembly: AssemblyVersion("1.10.4.0")]
[assembly: AssemblyFileVersion("1.10.4.0")]

namespace Qoder2APIHub
{
    internal static class NativeMethods
    {
        public const uint FILE_APPEND_DATA = 0x0004;
        public const uint GENERIC_READ = 0x80000000;
        public const uint FILE_SHARE_READ = 0x00000001;
        public const uint FILE_SHARE_WRITE = 0x00000002;
        public const uint FILE_SHARE_DELETE = 0x00000004;
        public const uint OPEN_EXISTING = 3;
        public const uint OPEN_ALWAYS = 4;
        public const uint FILE_ATTRIBUTE_NORMAL = 0x00000080;

        public const uint STARTF_USESHOWWINDOW = 0x00000001;
        public const uint STARTF_USESTDHANDLES = 0x00000100;
        public const short SW_HIDE = 0;

        public const uint CREATE_NEW_PROCESS_GROUP = 0x00000200;
        public const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
        public const uint CREATE_BREAKAWAY_FROM_JOB = 0x01000000;
        public const uint CREATE_NO_WINDOW = 0x08000000;

        public static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

        [StructLayout(LayoutKind.Sequential)]
        public struct SECURITY_ATTRIBUTES
        {
            public int nLength;
            public IntPtr lpSecurityDescriptor;
            [MarshalAs(UnmanagedType.Bool)]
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
            public uint dwFlags;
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

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll")]
        public static extern bool DestroyIcon(IntPtr handle);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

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
            [MarshalAs(UnmanagedType.Bool)] bool bInheritHandles,
            uint dwCreationFlags,
            IntPtr lpEnvironment,
            string lpCurrentDirectory,
            ref STARTUPINFO lpStartupInfo,
            out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool CloseHandle(IntPtr hObject);

        public static void EnableDpiAwareness()
        {
            try
            {
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                if (SetProcessDpiAwarenessContext(new IntPtr(-4)))
                {
                    return;
                }
            }
            catch
            {
                // Older Windows builds fall back to SetProcessDPIAware.
            }
            try
            {
                SetProcessDPIAware();
            }
            catch
            {
            }
        }
    }

    internal sealed class LauncherSettings
    {
        public string Host { get; set; }
        public int Port { get; set; }
        public string Proxy { get; set; }
        public bool AutoStartServiceOnLaunch { get; set; }
        public string CloseBehavior { get; set; } // ask, tray, exit_keep, exit_stop
        public bool TrayHintShown { get; set; }

        public LauncherSettings()
        {
            Host = "127.0.0.1";
            Port = 8790;
            Proxy = "";
            AutoStartServiceOnLaunch = true;
            CloseBehavior = "ask";
            TrayHintShown = false;
        }

        public static string GetSettingsPath(string repoHash)
        {
            string baseDir = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (string.IsNullOrEmpty(baseDir))
            {
                baseDir = Path.GetTempPath();
            }
            string dir = Path.Combine(baseDir, "Qoder2APIHub");
            return Path.Combine(dir, "settings-" + repoHash + ".json");
        }

        public static LauncherSettings Load(string path)
        {
            LauncherSettings s = new LauncherSettings();
            try
            {
                if (!File.Exists(path))
                {
                    return s;
                }
                string raw = File.ReadAllText(path, Encoding.UTF8);
                JavaScriptSerializer ser = new JavaScriptSerializer();
                Dictionary<string, object> data = ser.Deserialize<Dictionary<string, object>>(raw);
                if (data == null)
                {
                    return s;
                }
                object v;
                if (data.TryGetValue("host", out v) && v != null)
                {
                    string h = v.ToString().Trim();
                    if (h.Length > 0) s.Host = h;
                }
                if (data.TryGetValue("port", out v) && v != null)
                {
                    int p;
                    if (int.TryParse(v.ToString(), out p) && p >= 1 && p <= 65535) s.Port = p;
                }
                if (data.TryGetValue("proxy", out v) && v != null)
                {
                    s.Proxy = v.ToString().Trim();
                }
                if (data.TryGetValue("autoStartServiceOnLaunch", out v) && v is bool)
                {
                    s.AutoStartServiceOnLaunch = (bool)v;
                }
                if (data.TryGetValue("closeBehavior", out v) && v != null)
                {
                    string cb = v.ToString().Trim();
                    if (cb == "ask" || cb == "tray" || cb == "exit_keep" || cb == "exit_stop")
                    {
                        s.CloseBehavior = cb;
                    }
                }
                if (data.TryGetValue("trayHintShown", out v) && v is bool)
                {
                    s.TrayHintShown = (bool)v;
                }
            }
            catch
            {
            }
            return s;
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
                Dictionary<string, object> data = new Dictionary<string, object>();
                data["host"] = Host;
                data["port"] = Port;
                data["proxy"] = Proxy ?? "";
                data["autoStartServiceOnLaunch"] = AutoStartServiceOnLaunch;
                data["closeBehavior"] = CloseBehavior ?? "ask";
                data["trayHintShown"] = TrayHintShown;
                JavaScriptSerializer ser = new JavaScriptSerializer();
                string json = ser.Serialize(data);
                string tmp = path + ".tmp";
                File.WriteAllText(tmp, json, new UTF8Encoding(false));
                if (File.Exists(path))
                {
                    File.Delete(path);
                }
                File.Move(tmp, path);
            }
            catch
            {
            }
        }
    }

    internal sealed class ServiceSnapshot
    {
        public bool Running;
        public bool Healthy;
        public bool PortMismatch;
        public int Pid;
        public int RunningPort;
        public string Version;
        public string StartedIso;
        public string Realm;
        public int Accounts;
        public int AccountsReady;
        public bool ProxyEnabled;
        public string CosyVersion;
        public string CosyProfile;
        public string CosyUserAgent;
        public bool NativeUmidActive;
        public string NativeUmidSource;
        public string IntlGateway;
        public bool HttpPoolEnabled;
        public int PoolHits;
        public int PoolReturned;
        public int PoolDrained;
        public int RiskQueue;
        public int RiskRate;
        public int RiskRejected;
        public int RiskQuota;
        public string HealthError;
    }

    internal static class GatewayEngine
    {
        private const string RunRegPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string RunRegName = "Qoder2APIHub";

        public static readonly KeyValuePair<string, string>[] OptimizedDefaults = new KeyValuePair<string, string>[]
        {
            new KeyValuePair<string, string>("QD_IDENTITY_GUARD", "1"),
            new KeyValuePair<string, string>("QD_TRAFFIC_GUARD", "on"),
            new KeyValuePair<string, string>("QD_ADAPTIVE_THROTTLE", "on"),
            new KeyValuePair<string, string>("QD_STRUCTURED_TOOL_HISTORY_REALMS", "cn,intl"),
            new KeyValuePair<string, string>("QD_COSY_VERSION", "auto"),
            new KeyValuePair<string, string>("QD_COSY_CLI_PROFILE", "modern"),
            new KeyValuePair<string, string>("QD_COSY_NATIVE_UMID", "auto"),
            new KeyValuePair<string, string>("QD_INTL_GATEWAY", "https://api1.qoder.sh"),
            new KeyValuePair<string, string>("QD_PASSTHROUGH_PARAMS", "1"),
            new KeyValuePair<string, string>("QD_SESSION_CACHE", "memory"),
            new KeyValuePair<string, string>("QD_PROXY_DEFAULT_REALM", "intl")
        };

        public static string ResolveRepoRoot()
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string current = baseDir.TrimEnd('\\', '/');
            for (int i = 0; i < 4; i++)
            {
                if (File.Exists(Path.Combine(current, "qoder_proxy.py")))
                {
                    return current;
                }
                DirectoryInfo parent = Directory.GetParent(current);
                if (parent == null) break;
                current = parent.FullName;
            }
            string cwd = Environment.CurrentDirectory;
            if (File.Exists(Path.Combine(cwd, "qoder_proxy.py")))
            {
                return cwd;
            }
            return baseDir.TrimEnd('\\', '/');
        }

        public static string ComputeShortHash(string input)
        {
            using (SHA256 sha = SHA256.Create())
            {
                byte[] bytes = sha.ComputeHash(Encoding.UTF8.GetBytes((input ?? "").ToLowerInvariant()));
                StringBuilder sb = new StringBuilder(12);
                for (int i = 0; i < 6; i++)
                {
                    sb.Append(bytes[i].ToString("x2"));
                }
                return sb.ToString();
            }
        }

        public static bool IsAutoStartEnabled()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunRegPath, false))
                {
                    if (key == null) return false;
                    object val = key.GetValue(RunRegName);
                    if (val == null) return false;
                    string s = val.ToString();
                    string exe = Application.ExecutablePath;
                    return s.IndexOf(exe, StringComparison.OrdinalIgnoreCase) >= 0;
                }
            }
            catch
            {
                return false;
            }
        }

        public static void SetAutoStart(bool enable)
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunRegPath, true))
            {
                if (key == null) return;
                if (enable)
                {
                    string cmd = "\"" + Application.ExecutablePath + "\" --silent --autostart";
                    key.SetValue(RunRegName, cmd, RegistryValueKind.String);
                }
                else
                {
                    if (key.GetValue(RunRegName) != null)
                    {
                        key.DeleteValue(RunRegName, false);
                    }
                }
            }
        }

        public static string DetectInheritedProxy()
        {
            string[] names = new string[] { "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy" };
            for (int i = 0; i < names.Length; i++)
            {
                string v = Environment.GetEnvironmentVariable(names[i], EnvironmentVariableTarget.Process);
                if (!string.IsNullOrEmpty(v)) return v.Trim();
            }
            for (int i = 0; i < names.Length; i++)
            {
                string v = Environment.GetEnvironmentVariable(names[i], EnvironmentVariableTarget.User);
                if (!string.IsNullOrEmpty(v)) return v.Trim();
            }
            for (int i = 0; i < names.Length; i++)
            {
                string v = Environment.GetEnvironmentVariable(names[i], EnvironmentVariableTarget.Machine);
                if (!string.IsNullOrEmpty(v)) return v.Trim();
            }
            return "";
        }

        public static string ResolvePythonExecutable(string repoRoot)
        {
            string embedded = Path.Combine(Path.Combine(repoRoot, "python"), "python.exe");
            if (File.Exists(embedded) && VerifyExecutable(embedded, "--version"))
            {
                return embedded;
            }

            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            string[] dirs = pathEnv.Split(';');
            string[] candidates = new string[] { "python.exe", "py.exe" };
            for (int c = 0; c < candidates.Length; c++)
            {
                for (int d = 0; d < dirs.Length; d++)
                {
                    string dir = dirs[d].Trim().Trim('"');
                    if (string.IsNullOrEmpty(dir)) continue;
                    string full = Path.Combine(dir, candidates[c]);
                    if (File.Exists(full))
                    {
                        // Skip WindowsApp Store stub if it cannot run python --version
                        if (VerifyExecutable(full, "--version"))
                        {
                            return full;
                        }
                    }
                }
            }

            // Fallback to common local install paths
            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (!string.IsNullOrEmpty(localApp))
            {
                string pyRoot = Path.Combine(Path.Combine(localApp, "Programs"), "Python");
                if (Directory.Exists(pyRoot))
                {
                    string[] pyDirs = Directory.GetDirectories(pyRoot, "Python*");
                    Array.Sort(pyDirs);
                    Array.Reverse(pyDirs);
                    for (int i = 0; i < pyDirs.Length; i++)
                    {
                        string exe = Path.Combine(pyDirs[i], "python.exe");
                        if (File.Exists(exe) && VerifyExecutable(exe, "--version"))
                        {
                            return exe;
                        }
                    }
                }
            }

            return null;
        }

        private static bool VerifyExecutable(string exePath, string args)
        {
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = exePath;
                psi.Arguments = args;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                using (Process p = Process.Start(psi))
                {
                    if (p == null) return false;
                    string output = p.StandardOutput.ReadToEnd() + p.StandardError.ReadToEnd();
                    if (!p.WaitForExit(3000))
                    {
                        try { p.Kill(); } catch { }
                        return false;
                    }
                    return p.ExitCode == 0 && output.IndexOf("Python", StringComparison.OrdinalIgnoreCase) >= 0;
                }
            }
            catch
            {
                return false;
            }
        }

        public static string GetProcessCommandLine(int pid)
        {
            if (pid <= 0) return null;
            try
            {
                using (ManagementObjectSearcher searcher = new ManagementObjectSearcher(
                    "SELECT CommandLine FROM Win32_Process WHERE ProcessId = " + pid))
                {
                    foreach (ManagementObject obj in searcher.Get())
                    {
                        object cmd = obj["CommandLine"];
                        return cmd != null ? cmd.ToString() : "";
                    }
                }
            }
            catch
            {
            }
            return null;
        }

        public static bool IsQoderProxyPid(int pid, out string cmdLine)
        {
            cmdLine = GetProcessCommandLine(pid);
            if (string.IsNullOrEmpty(cmdLine)) return false;
            return cmdLine.IndexOf("qoder_proxy.py", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        public static int ExtractPortFromCommandLine(string cmdLine, int fallback)
        {
            if (string.IsNullOrEmpty(cmdLine)) return fallback;
            Match m = Regex.Match(cmdLine, @"--port\s+(\d+)(?:\s|$)");
            if (m.Success)
            {
                int p;
                if (int.TryParse(m.Groups[1].Value, out p)) return p;
            }
            return fallback;
        }

        public static int ReadPidFile(string repoRoot)
        {
            string pidPath = Path.Combine(repoRoot, "qoder-proxy.pid");
            if (!File.Exists(pidPath)) return 0;
            try
            {
                string raw = File.ReadAllText(pidPath, Encoding.UTF8).Trim();
                int pid;
                if (int.TryParse(raw, out pid) && pid > 0) return pid;
            }
            catch
            {
            }
            return 0;
        }

        public static SortedDictionary<string, string> BuildCleanEnvironment(string repoRoot, string customProxy)
        {
            SortedDictionary<string, string> env = new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);

            // Inherit process environment cleanly without case-duplicate keys.
            IDictionary procEnv = Environment.GetEnvironmentVariables(EnvironmentVariableTarget.Process);
            foreach (DictionaryEntry de in procEnv)
            {
                string key = de.Key != null ? de.Key.ToString() : "";
                string val = de.Value != null ? de.Value.ToString() : "";
                if (string.IsNullOrEmpty(key)) continue;

                // Canonicalize proxy keys to uppercase to match start-qoder-proxy.bat.
                string upper = key.ToUpperInvariant();
                if (upper == "HTTP_PROXY" || upper == "HTTPS_PROXY" || upper == "NO_PROXY" || upper == "ALL_PROXY")
                {
                    string existing;
                    if (!env.TryGetValue(upper, out existing) || string.IsNullOrEmpty(existing))
                    {
                        if (!string.IsNullOrEmpty(val))
                        {
                            env[upper] = val;
                        }
                    }
                    continue;
                }

                if (!env.ContainsKey(key) || string.IsNullOrEmpty(env[key]))
                {
                    env[key] = val;
                }
            }

            // Refresh proxy env vars from User/Machine if missing in Process env.
            string[] proxyKeys = new string[] { "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY" };
            for (int i = 0; i < proxyKeys.Length; i++)
            {
                string pk = proxyKeys[i];
                string cur;
                if (!env.TryGetValue(pk, out cur) || string.IsNullOrEmpty(cur))
                {
                    string u = Environment.GetEnvironmentVariable(pk, EnvironmentVariableTarget.User);
                    if (string.IsNullOrEmpty(u))
                    {
                        u = Environment.GetEnvironmentVariable(pk.ToLowerInvariant(), EnvironmentVariableTarget.User);
                    }
                    if (string.IsNullOrEmpty(u))
                    {
                        u = Environment.GetEnvironmentVariable(pk, EnvironmentVariableTarget.Machine);
                    }
                    if (!string.IsNullOrEmpty(u))
                    {
                        env[pk] = u.Trim();
                    }
                }
            }

            // Apply explicit user proxy override from GUI if provided.
            if (!string.IsNullOrEmpty(customProxy) && customProxy.Trim().Length > 0)
            {
                string p = customProxy.Trim();
                env["HTTP_PROXY"] = p;
                env["HTTPS_PROXY"] = p;
            }

            // Set log redirection & UTF-8 I/O.
            if (!env.ContainsKey("QD_LOG_DIR") || string.IsNullOrEmpty(env["QD_LOG_DIR"]))
            {
                env["QD_LOG_DIR"] = Path.Combine(repoRoot, "logs");
            }
            env["QD_LOG_REDIRECTED"] = "1";
            if (!env.ContainsKey("PYTHONIOENCODING") || string.IsNullOrEmpty(env["PYTHONIOENCODING"]))
            {
                env["PYTHONIOENCODING"] = "utf-8";
            }

            // Inject all 11 single-account / Claude Code defaults if not already overridden.
            for (int i = 0; i < OptimizedDefaults.Length; i++)
            {
                string k = OptimizedDefaults[i].Key;
                string existing;
                if (!env.TryGetValue(k, out existing) || string.IsNullOrEmpty(existing))
                {
                    env[k] = OptimizedDefaults[i].Value;
                }
            }

            return env;
        }

        private static string SerializeEnvironmentBlock(SortedDictionary<string, string> env)
        {
            StringBuilder sb = new StringBuilder();
            foreach (KeyValuePair<string, string> kv in env)
            {
                sb.Append(kv.Key);
                sb.Append('=');
                sb.Append(kv.Value ?? "");
                sb.Append('\0');
            }
            sb.Append('\0');
            return sb.ToString();
        }

        public static bool ProbeHealth(int port, int timeoutMs, out Dictionary<string, object> parsed, out string error)
        {
            parsed = null;
            error = null;
            string url = "http://127.0.0.1:" + port + "/health";
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(url);
                req.Method = "GET";
                req.Timeout = timeoutMs;
                req.ReadWriteTimeout = timeoutMs;
                req.Proxy = null; // Critical: never send 127.0.0.1 through system proxy!
                req.KeepAlive = false;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                using (Stream st = resp.GetResponseStream())
                using (StreamReader reader = new StreamReader(st, Encoding.UTF8))
                {
                    string body = reader.ReadToEnd();
                    JavaScriptSerializer ser = new JavaScriptSerializer();
                    parsed = ser.Deserialize<Dictionary<string, object>>(body);
                    return parsed != null;
                }
            }
            catch (Exception ex)
            {
                error = ex.Message;
                return false;
            }
        }

        private static string GetStr(Dictionary<string, object> d, string key, string defVal)
        {
            if (d == null) return defVal;
            object v;
            if (d.TryGetValue(key, out v) && v != null) return v.ToString();
            return defVal;
        }

        private static int GetInt(Dictionary<string, object> d, string key, int defVal)
        {
            if (d == null) return defVal;
            object v;
            if (d.TryGetValue(key, out v) && v != null)
            {
                int n;
                if (int.TryParse(v.ToString(), out n)) return n;
            }
            return defVal;
        }

        private static bool GetBool(Dictionary<string, object> d, string key, bool defVal)
        {
            if (d == null) return defVal;
            object v;
            if (d.TryGetValue(key, out v) && v is bool) return (bool)v;
            return defVal;
        }

        private static Dictionary<string, object> GetDict(Dictionary<string, object> d, string key)
        {
            if (d == null) return null;
            object v;
            if (d.TryGetValue(key, out v))
            {
                return v as Dictionary<string, object>;
            }
            return null;
        }

        public static ServiceSnapshot Inspect(string repoRoot, int configuredPort)
        {
            ServiceSnapshot snap = new ServiceSnapshot();
            snap.RunningPort = configuredPort;

            int pidFromFile = ReadPidFile(repoRoot);
            string cmdLine = null;
            if (pidFromFile > 0 && IsQoderProxyPid(pidFromFile, out cmdLine))
            {
                snap.Running = true;
                snap.Pid = pidFromFile;
                snap.RunningPort = ExtractPortFromCommandLine(cmdLine, configuredPort);
                snap.PortMismatch = (snap.RunningPort != configuredPort);
            }

            Dictionary<string, object> health;
            string healthErr;
            int probePort = snap.Running ? snap.RunningPort : configuredPort;
            if (ProbeHealth(probePort, 1500, out health, out healthErr))
            {
                string svc = GetStr(health, "service", "");
                if (svc == "qoder-proxy")
                {
                    snap.Healthy = GetBool(health, "ok", true);
                    snap.Running = true;
                    snap.RunningPort = probePort;
                    int hpid = GetInt(health, "pid", 0);
                    if (hpid > 0) snap.Pid = hpid;
                    snap.Version = GetStr(health, "version", "");
                    snap.StartedIso = GetStr(health, "started_iso", "");
                    snap.Realm = GetStr(health, "realm", "").ToUpperInvariant();
                    snap.Accounts = GetInt(health, "accounts", 0);
                    snap.AccountsReady = GetInt(health, "accounts_ready", 0);

                    Dictionary<string, object> env = GetDict(health, "env");
                    snap.ProxyEnabled = GetBool(env, "proxy", false);
                    snap.CosyVersion = GetStr(env, "cosy_version", "");
                    snap.CosyProfile = GetStr(env, "cosy_cli_profile", "");
                    snap.CosyUserAgent = GetStr(env, "cosy_user_agent", "");
                    snap.NativeUmidActive = GetBool(env, "cosy_native_umid_active", false);
                    snap.NativeUmidSource = GetStr(env, "cosy_native_umid_source", "");
                    snap.IntlGateway = GetStr(env, "intl_gateway", "");

                    Dictionary<string, object> pool = GetDict(health, "http_pool");
                    snap.HttpPoolEnabled = GetBool(pool, "enabled", false);
                    snap.PoolHits = GetInt(pool, "hits", 0);
                    snap.PoolReturned = GetInt(pool, "returned", 0);
                    snap.PoolDrained = GetInt(pool, "drained", 0);

                    Dictionary<string, object> risk = GetDict(health, "risk");
                    snap.RiskQueue = GetInt(risk, "queue", 0);
                    snap.RiskRate = GetInt(risk, "rate", 0);
                    snap.RiskRejected = GetInt(risk, "rejected", 0);
                    snap.RiskQuota = GetInt(risk, "quota", 0);
                }
                else
                {
                    snap.HealthError = "端口 " + probePort + " 已被其他程序占用";
                }
            }
            else
            {
                snap.HealthError = healthErr;
            }

            return snap;
        }

        private static bool TestTcpOpen(int port)
        {
            TcpClient tc = null;
            try
            {
                tc = new TcpClient();
                IAsyncResult ar = tc.BeginConnect("127.0.0.1", port, null, null);
                bool ok = ar.AsyncWaitHandle.WaitOne(350);
                if (!ok) return false;
                tc.EndConnect(ar);
                return true;
            }
            catch
            {
                return false;
            }
            finally
            {
                if (tc != null)
                {
                    try { tc.Close(); } catch { }
                }
            }
        }

        public static bool StartService(string repoRoot, LauncherSettings settings, out string message)
        {
            string scriptPath = Path.Combine(repoRoot, "qoder_proxy.py");
            if (!File.Exists(scriptPath))
            {
                message = "未在当前目录找到 qoder_proxy.py：" + repoRoot;
                return false;
            }

            ServiceSnapshot existing = Inspect(repoRoot, settings.Port);
            if (existing.Running && existing.Healthy)
            {
                if (existing.PortMismatch)
                {
                    message = "网关已在端口 " + existing.RunningPort + " 运行 (PID " + existing.Pid + ")，请先停止再切换端口。";
                    return false;
                }
                message = "网关已在运行中 (PID " + existing.Pid + ")";
                return true;
            }

            string pyExe = ResolvePythonExecutable(repoRoot);
            if (string.IsNullOrEmpty(pyExe))
            {
                message = "未找到可用的 Python 3.9+（请确认 python 已加入 PATH）。";
                return false;
            }

            string logDir = Path.Combine(repoRoot, "logs");
            Directory.CreateDirectory(logDir);
            string outLog = Path.Combine(logDir, "gateway.log");
            string errLog = Path.Combine(logDir, "gateway.err.log");
            string pidFile = Path.Combine(repoRoot, "qoder-proxy.pid");

            SortedDictionary<string, string> env = BuildCleanEnvironment(repoRoot, settings.Proxy);
            string envBlock = SerializeEnvironmentBlock(env);

            string host = string.IsNullOrEmpty(settings.Host) ? "127.0.0.1" : settings.Host.Trim();
            string cmd = "\"" + pyExe + "\" \"" + scriptPath + "\" --host " + host
                + " --port " + settings.Port + " --pid-file \"" + pidFile + "\"";

            IntPtr hIn = NativeMethods.INVALID_HANDLE_VALUE;
            IntPtr hOut = NativeMethods.INVALID_HANDLE_VALUE;
            IntPtr hErr = NativeMethods.INVALID_HANDLE_VALUE;
            IntPtr envPtr = IntPtr.Zero;
            NativeMethods.PROCESS_INFORMATION pi = new NativeMethods.PROCESS_INFORMATION();

            try
            {
                NativeMethods.SECURITY_ATTRIBUTES sa = new NativeMethods.SECURITY_ATTRIBUTES();
                sa.nLength = Marshal.SizeOf(typeof(NativeMethods.SECURITY_ATTRIBUTES));
                sa.lpSecurityDescriptor = IntPtr.Zero;
                sa.bInheritHandle = true;

                hIn = NativeMethods.CreateFileW(
                    "NUL",
                    NativeMethods.GENERIC_READ,
                    NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE,
                    ref sa,
                    NativeMethods.OPEN_EXISTING,
                    NativeMethods.FILE_ATTRIBUTE_NORMAL,
                    IntPtr.Zero);

                hOut = NativeMethods.CreateFileW(
                    outLog,
                    NativeMethods.FILE_APPEND_DATA,
                    NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE | NativeMethods.FILE_SHARE_DELETE,
                    ref sa,
                    NativeMethods.OPEN_ALWAYS,
                    NativeMethods.FILE_ATTRIBUTE_NORMAL,
                    IntPtr.Zero);

                hErr = NativeMethods.CreateFileW(
                    errLog,
                    NativeMethods.FILE_APPEND_DATA,
                    NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE | NativeMethods.FILE_SHARE_DELETE,
                    ref sa,
                    NativeMethods.OPEN_ALWAYS,
                    NativeMethods.FILE_ATTRIBUTE_NORMAL,
                    IntPtr.Zero);

                if (hOut == NativeMethods.INVALID_HANDLE_VALUE || hErr == NativeMethods.INVALID_HANDLE_VALUE)
                {
                    message = "无法打开日志文件（错误码 " + Marshal.GetLastWin32Error() + "）。";
                    return false;
                }

                NativeMethods.STARTUPINFO si = new NativeMethods.STARTUPINFO();
                si.cb = Marshal.SizeOf(typeof(NativeMethods.STARTUPINFO));
                si.dwFlags = NativeMethods.STARTF_USESHOWWINDOW | NativeMethods.STARTF_USESTDHANDLES;
                si.wShowWindow = NativeMethods.SW_HIDE;
                si.hStdInput = (hIn != NativeMethods.INVALID_HANDLE_VALUE) ? hIn : IntPtr.Zero;
                si.hStdOutput = hOut;
                si.hStdError = hErr;

                envPtr = Marshal.StringToHGlobalUni(envBlock);

                uint baseFlags = NativeMethods.CREATE_NO_WINDOW
                    | NativeMethods.CREATE_UNICODE_ENVIRONMENT
                    | NativeMethods.CREATE_NEW_PROCESS_GROUP;

                StringBuilder cmdBuf = new StringBuilder(cmd);
                bool started = NativeMethods.CreateProcessW(
                    null,
                    cmdBuf,
                    IntPtr.Zero,
                    IntPtr.Zero,
                    true,
                    baseFlags | NativeMethods.CREATE_BREAKAWAY_FROM_JOB,
                    envPtr,
                    repoRoot,
                    ref si,
                    out pi);

                if (!started)
                {
                    // Retry without CREATE_BREAKAWAY_FROM_JOB if job policy disallows breakaway.
                    cmdBuf = new StringBuilder(cmd);
                    started = NativeMethods.CreateProcessW(
                        null,
                        cmdBuf,
                        IntPtr.Zero,
                        IntPtr.Zero,
                        true,
                        baseFlags,
                        envPtr,
                        repoRoot,
                        ref si,
                        out pi);
                }

                if (!started)
                {
                    message = "拉起 Python 失败（Win32 错误码 " + Marshal.GetLastWin32Error() + "）。";
                    return false;
                }
            }
            finally
            {
                if (envPtr != IntPtr.Zero) Marshal.FreeHGlobal(envPtr);
                if (hIn != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hIn);
                if (hOut != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hOut);
                if (hErr != NativeMethods.INVALID_HANDLE_VALUE) NativeMethods.CloseHandle(hErr);
                if (pi.hThread != IntPtr.Zero) NativeMethods.CloseHandle(pi.hThread);
                if (pi.hProcess != IntPtr.Zero) NativeMethods.CloseHandle(pi.hProcess);
            }

            int spawnedPid = pi.dwProcessId;
            // Wait up to 15s for port + /health to come online.
            for (int i = 0; i < 30; i++)
            {
                Thread.Sleep(500);
                if (TestTcpOpen(settings.Port))
                {
                    Dictionary<string, object> health;
                    string err;
                    if (ProbeHealth(settings.Port, 1200, out health, out err)
                        && GetStr(health, "service", "") == "qoder-proxy")
                    {
                        message = "网关已启动 (PID " + spawnedPid + "，端口 " + settings.Port + ")";
                        return true;
                    }
                }

                bool alive = false;
                try
                {
                    using (Process p = Process.GetProcessById(spawnedPid))
                    {
                        alive = !p.HasExited;
                    }
                }
                catch
                {
                    alive = false;
                }

                if (!alive)
                {
                    string tail = ReadLastNonEmptyLine(errLog);
                    message = "网关启动后立即退出" + (string.IsNullOrEmpty(tail) ? "，请查看 logs\\gateway.err.log" : "：" + tail);
                    return false;
                }
            }

            message = "进程已启动 (PID " + spawnedPid + ")，但端口 " + settings.Port + " 暂未就绪，请检查日志。";
            return false;
        }

        public static bool StopService(string repoRoot, int configuredPort, out string message)
        {
            ServiceSnapshot snap = Inspect(repoRoot, configuredPort);
            int targetPid = snap.Pid;
            if (targetPid <= 0)
            {
                targetPid = ReadPidFile(repoRoot);
            }

            string pidPath = Path.Combine(repoRoot, "qoder-proxy.pid");
            if (targetPid <= 0)
            {
                CleanupPidFile(pidPath);
                message = "服务当前未运行。";
                return true;
            }

            string cmdLine;
            if (!IsQoderProxyPid(targetPid, out cmdLine))
            {
                CleanupPidFile(pidPath);
                message = "PID " + targetPid + " 不是 qoder_proxy.py（已忽略并清理陈旧 PID 文件）。";
                return true;
            }

            try
            {
                using (Process p = Process.GetProcessById(targetPid))
                {
                    if (!p.HasExited)
                    {
                        p.Kill();
                        p.WaitForExit(4000);
                    }
                }
            }
            catch (ArgumentException)
            {
                // Already exited.
            }
            catch (Exception ex)
            {
                message = "停止进程 PID " + targetPid + " 失败：" + ex.Message;
                return false;
            }

            CleanupPidFile(pidPath);
            message = "已停止网关服务 (PID " + targetPid + ")";
            return true;
        }

        private static void CleanupPidFile(string pidPath)
        {
            try
            {
                if (File.Exists(pidPath)) File.Delete(pidPath);
            }
            catch
            {
            }
        }

        private static string ReadLastNonEmptyLine(string path)
        {
            try
            {
                if (!File.Exists(path)) return "";
                string[] lines;
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                using (StreamReader sr = new StreamReader(fs, Encoding.UTF8))
                {
                    string all = sr.ReadToEnd();
                    lines = all.Split(new char[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
                }
                if (lines.Length == 0) return "";
                string last = lines[lines.Length - 1].Trim();
                return last.Length > 120 ? last.Substring(0, 120) + "..." : last;
            }
            catch
            {
                return "";
            }
        }

        public static Icon CreateStatusTrayIcon(Color dotColor, out IntPtr hIcon)
        {
            using (Bitmap bmp = new Bitmap(32, 32))
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
                g.Clear(Color.Transparent);

                using (GraphicsPath bgPath = RoundedRect(new Rectangle(1, 1, 29, 29), 7))
                using (LinearGradientBrush grad = new LinearGradientBrush(
                    new Rectangle(0, 0, 32, 32),
                    Color.FromArgb(37, 99, 235),
                    Color.FromArgb(79, 70, 229),
                    45f))
                {
                    g.FillPath(grad, bgPath);
                }

                // Stylized crisp "Q"
                using (Pen qPen = new Pen(Color.White, 3.2f))
                {
                    qPen.StartCap = LineCap.Round;
                    qPen.EndCap = LineCap.Round;
                    g.DrawEllipse(qPen, 8f, 7f, 14f, 14f);
                    g.DrawLine(qPen, 18.5f, 18.5f, 23.2f, 23.2f);
                }

                // Live status indicator dot (bottom-right)
                using (SolidBrush ring = new SolidBrush(Color.White))
                {
                    g.FillEllipse(ring, 19, 19, 12, 12);
                }
                using (SolidBrush dot = new SolidBrush(dotColor))
                {
                    g.FillEllipse(dot, 21, 21, 8, 8);
                }

                hIcon = bmp.GetHicon();
                return Icon.FromHandle(hIcon);
            }
        }

        public static GraphicsPath RoundedRect(Rectangle bounds, int radius)
        {
            int d = radius * 2;
            GraphicsPath path = new GraphicsPath();
            path.AddArc(bounds.X, bounds.Y, d, d, 180, 90);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270, 90);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0, 90);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    internal sealed class CloseActionDialog : Form
    {
        private RadioButton _rbTray;
        private RadioButton _rbExitKeep;
        private RadioButton _rbExitStop;
        private CheckBox _chkRemember;

        public string SelectedAction { get; private set; }
        public bool RememberChoice { get { return _chkRemember.Checked; } }

        public CloseActionDialog()
        {
            SuspendLayout();
            Text = "关闭 Qoder2API Hub";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.CenterParent;
            ClientSize = new Size(410, 215);
            BackColor = Color.White;
            Font = new Font("Microsoft YaHei UI", 9f);

            Label lbl = new Label();
            lbl.Text = "请选择点击关闭按钮时的操作：";
            lbl.AutoSize = true;
            lbl.Location = new Point(20, 18);
            lbl.ForeColor = Color.FromArgb(15, 23, 42);
            Controls.Add(lbl);

            _rbTray = new RadioButton();
            _rbTray.Text = "最小化到系统托盘（推荐，服务保持运行）";
            _rbTray.AutoSize = true;
            _rbTray.Checked = true;
            _rbTray.Location = new Point(24, 48);
            Controls.Add(_rbTray);

            _rbExitKeep = new RadioButton();
            _rbExitKeep.Text = "退出控制端，但保持后台网关继续运行";
            _rbExitKeep.AutoSize = true;
            _rbExitKeep.Location = new Point(24, 78);
            Controls.Add(_rbExitKeep);

            _rbExitStop = new RadioButton();
            _rbExitStop.Text = "停止网关服务并完全退出";
            _rbExitStop.AutoSize = true;
            _rbExitStop.Location = new Point(24, 108);
            Controls.Add(_rbExitStop);

            _chkRemember = new CheckBox();
            _chkRemember.Text = "记住我的选择，下次不再询问";
            _chkRemember.AutoSize = true;
            _chkRemember.ForeColor = Color.FromArgb(100, 116, 139);
            _chkRemember.Location = new Point(24, 140);
            Controls.Add(_chkRemember);

            Button btnOk = new Button();
            btnOk.Text = "确定";
            btnOk.Size = new Size(88, 30);
            btnOk.Location = new Point(206, 172);
            btnOk.FlatStyle = FlatStyle.Flat;
            btnOk.BackColor = Color.FromArgb(37, 99, 235);
            btnOk.ForeColor = Color.White;
            btnOk.FlatAppearance.BorderSize = 0;
            btnOk.Click += delegate
            {
                if (_rbTray.Checked) SelectedAction = "tray";
                else if (_rbExitKeep.Checked) SelectedAction = "exit_keep";
                else SelectedAction = "exit_stop";
                DialogResult = DialogResult.OK;
                Close();
            };
            Controls.Add(btnOk);

            Button btnCancel = new Button();
            btnCancel.Text = "取消";
            btnCancel.Size = new Size(88, 30);
            btnCancel.Location = new Point(302, 172);
            btnCancel.FlatStyle = FlatStyle.Flat;
            btnCancel.BackColor = Color.FromArgb(241, 245, 249);
            btnCancel.ForeColor = Color.FromArgb(51, 65, 85);
            btnCancel.FlatAppearance.BorderColor = Color.FromArgb(203, 213, 225);
            btnCancel.DialogResult = DialogResult.Cancel;
            Controls.Add(btnCancel);

            AcceptButton = btnOk;
            CancelButton = btnCancel;
            AutoScaleDimensions = new SizeF(96f, 96f);
            AutoScaleMode = AutoScaleMode.Dpi;
            ResumeLayout(false);
            PerformLayout();
        }
    }

    internal sealed class MainForm : Form
    {
        private readonly string _repoRoot;
        private readonly string _settingsPath;
        private readonly LauncherSettings _settings;
        private readonly bool _startSilent;
        private readonly bool _forceAutoStart;
        private readonly bool _noAutoStart;

        private bool _isBusy;
        private bool _allowClose;
        private bool _suppressUiEvents;
        private int _pollInFlight;
        private ServiceSnapshot _lastSnap;

        private System.Windows.Forms.Timer _pollTimer;
        private NotifyIcon _trayIcon;
        private IntPtr _currentTrayHicon = IntPtr.Zero;
        private string _trayStateKey = "";

        // Header controls
        private Label _lblVersion;
        private Label _lblStatusPill;

        // Status card controls
        private LinkLabel _lnkDashboard;
        private Button _btnCopyApi;
        private Label _lblPidInfo;
        private Label _lblAccountNet;
        private Label _lblProtocol;
        private Label _lblPoolRisk;

        // Action buttons
        private Button _btnStart;
        private Button _btnRestart;
        private Button _btnStop;
        private Button _btnOpenWeb;

        // Config controls
        private ComboBox _cboHost;
        private NumericUpDown _numPort;
        private Button _btnApplyNet;
        private TextBox _txtProxy;
        private Label _lblProxyHint;
        private CheckBox _chkBootAutoStart;
        private CheckBox _chkLaunchAutoStart;
        private ComboBox _cboCloseBehavior;

        // Footer
        private Label _lblFooterMsg;

        // Tray menu items
        private ToolStripMenuItem _mnuStart;
        private ToolStripMenuItem _mnuRestart;
        private ToolStripMenuItem _mnuStop;
        private ToolStripMenuItem _mnuOpenWeb;
        private ToolStripMenuItem _mnuStatusHeader;

        public MainForm(string repoRoot, string settingsPath, LauncherSettings settings,
            bool startSilent, bool forceAutoStart, bool noAutoStart)
        {
            _repoRoot = repoRoot;
            _settingsPath = settingsPath;
            _settings = settings;
            _startSilent = startSilent;
            _forceAutoStart = forceAutoStart;
            _noAutoStart = noAutoStart;

            InitializeUi();
            InitializeTray();

            _pollTimer = new System.Windows.Forms.Timer();
            _pollTimer.Interval = 2500;
            _pollTimer.Tick += delegate { TriggerRefresh(false); };
            _pollTimer.Start();
        }

        protected override void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            LoadSettingsToUi();

            if (_startSilent)
            {
                BeginInvoke(new Action(delegate
                {
                    Hide();
                    ShowInTaskbar = false;
                }));
            }

            // Initial inspect + optional auto-start on background thread
            ThreadPool.QueueUserWorkItem(delegate
            {
                ServiceSnapshot snap = GatewayEngine.Inspect(_repoRoot, _settings.Port);
                ApplySnapshotSafe(snap);

                bool shouldAutoStart = !_noAutoStart && (_forceAutoStart || _settings.AutoStartServiceOnLaunch);
                if (shouldAutoStart && !snap.Running)
                {
                    BeginInvoke(new Action(delegate
                    {
                        RunActionAsync("启动服务", delegate
                        {
                            string msg;
                            bool ok = GatewayEngine.StartService(_repoRoot, _settings, out msg);
                            return new KeyValuePair<bool, string>(ok, msg);
                        });
                    }));
                }
                else if (snap.Running && snap.Healthy)
                {
                    SetFooterSafe("已自动接入运行中的网关 (PID " + snap.Pid + "，端口 " + snap.RunningPort + ")", false);
                }
                else
                {
                    SetFooterSafe("就绪 · 点击「启动服务」即可在后台运行", false);
                }
            });
        }

        private void InitializeUi()
        {
            SuspendLayout();
            Text = "Qoder2API Hub";
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(572, 560);
            BackColor = Color.FromArgb(248, 250, 252);
            Font = new Font("Microsoft YaHei UI", 9f);

            try
            {
                Icon exeIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (exeIcon != null) Icon = exeIcon;
            }
            catch
            {
            }

            // ===== Top Header =====
            Panel header = new Panel();
            header.BackColor = Color.White;
            header.Location = new Point(0, 0);
            header.Size = new Size(572, 68);
            header.Paint += delegate(object s, PaintEventArgs pe)
            {
                pe.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                using (Pen border = new Pen(Color.FromArgb(226, 232, 240)))
                {
                    pe.Graphics.DrawLine(border, 0, header.Height - 1, header.Width, header.Height - 1);
                }
                // DPI-proportional vector logo badge
                float sc = header.Height / 68f;
                int bx = (int)Math.Round(18f * sc);
                int by = (int)Math.Round(15f * sc);
                int bw = (int)Math.Round(38f * sc);
                int br = Math.Max(4, (int)Math.Round(9f * sc));
                Rectangle logoRect = new Rectangle(bx, by, bw, bw);
                using (GraphicsPath p = GatewayEngine.RoundedRect(logoRect, br))
                using (LinearGradientBrush grad = new LinearGradientBrush(
                    logoRect,
                    Color.FromArgb(37, 99, 235),
                    Color.FromArgb(79, 70, 229),
                    45f))
                {
                    pe.Graphics.FillPath(grad, p);
                }
                using (Pen qPen = new Pen(Color.White, 3.0f * sc))
                {
                    qPen.StartCap = LineCap.Round;
                    qPen.EndCap = LineCap.Round;
                    pe.Graphics.DrawEllipse(qPen, 27.5f * sc, 23.5f * sc, 16f * sc, 16f * sc);
                    pe.Graphics.DrawLine(qPen, 39.5f * sc, 36.5f * sc, 45.5f * sc, 42.5f * sc);
                }
            };
            Controls.Add(header);

            Label lblTitle = new Label();
            lblTitle.Text = "Qoder2API Hub";
            lblTitle.Font = new Font("Microsoft YaHei UI", 12.5f, FontStyle.Bold);
            lblTitle.ForeColor = Color.FromArgb(15, 23, 42);
            lblTitle.AutoSize = true;
            lblTitle.Location = new Point(66, 13);
            header.Controls.Add(lblTitle);

            _lblVersion = new Label();
            _lblVersion.Text = "桌面托盘控制端";
            _lblVersion.Font = new Font("Microsoft YaHei UI", 8.5f);
            _lblVersion.ForeColor = Color.FromArgb(100, 116, 139);
            _lblVersion.AutoSize = true;
            _lblVersion.Location = new Point(68, 39);
            header.Controls.Add(_lblVersion);

            _lblStatusPill = new Label();
            _lblStatusPill.Text = "● 检测中...";
            _lblStatusPill.Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Bold);
            _lblStatusPill.TextAlign = ContentAlignment.MiddleCenter;
            _lblStatusPill.Size = new Size(116, 28);
            _lblStatusPill.Location = new Point(438, 20);
            _lblStatusPill.BackColor = Color.FromArgb(241, 245, 249);
            _lblStatusPill.ForeColor = Color.FromArgb(71, 85, 105);
            header.Controls.Add(_lblStatusPill);

            // ===== Card 1: Service Status =====
            Panel cardStatus = CreateCard(18, 82, 536, 184);
            Controls.Add(cardStatus);

            AddCardTitle(cardStatus, "运行状态与实时监控");

            AddFieldLabel(cardStatus, "管理面板", 16, 40);
            _lnkDashboard = new LinkLabel();
            _lnkDashboard.Text = "http://127.0.0.1:8790/";
            _lnkDashboard.LinkColor = Color.FromArgb(37, 99, 235);
            _lnkDashboard.ActiveLinkColor = Color.FromArgb(29, 78, 216);
            _lnkDashboard.LinkBehavior = LinkBehavior.HoverUnderline;
            _lnkDashboard.AutoSize = true;
            _lnkDashboard.Location = new Point(98, 43);
            _lnkDashboard.Click += delegate { OpenDashboard(); };
            cardStatus.Controls.Add(_lnkDashboard);

            _btnCopyApi = new Button();
            _btnCopyApi.Text = "复制 API (/v1)";
            _btnCopyApi.Font = new Font("Microsoft YaHei UI", 8f);
            _btnCopyApi.Size = new Size(98, 24);
            _btnCopyApi.Location = new Point(420, 39);
            _btnCopyApi.FlatStyle = FlatStyle.Flat;
            _btnCopyApi.BackColor = Color.FromArgb(241, 245, 249);
            _btnCopyApi.ForeColor = Color.FromArgb(51, 65, 85);
            _btnCopyApi.FlatAppearance.BorderColor = Color.FromArgb(203, 213, 225);
            _btnCopyApi.Cursor = Cursors.Hand;
            _btnCopyApi.Click += delegate { CopyApiUrl(); };
            cardStatus.Controls.Add(_btnCopyApi);

            AddFieldLabel(cardStatus, "进程信息", 16, 68);
            _lblPidInfo = AddValueLabel(cardStatus, "正在检测后台进程...", 98, 68, 422);

            AddFieldLabel(cardStatus, "账号网络", 16, 96);
            _lblAccountNet = AddValueLabel(cardStatus, "-", 98, 96, 422);

            AddFieldLabel(cardStatus, "协议伪装", 16, 124);
            _lblProtocol = AddValueLabel(cardStatus, "-", 98, 124, 422);

            AddFieldLabel(cardStatus, "连接风控", 16, 152);
            _lblPoolRisk = AddValueLabel(cardStatus, "-", 98, 152, 422);

            // ===== Primary Action Bar =====
            _btnStart = CreateActionButton("启动服务", 18, 278, 118, 36,
                Color.FromArgb(37, 99, 235), Color.White, Color.FromArgb(37, 99, 235));
            _btnStart.Click += delegate
            {
                SaveNetworkFieldsOnly();
                RunActionAsync("启动服务", delegate
                {
                    string msg;
                    bool ok = GatewayEngine.StartService(_repoRoot, _settings, out msg);
                    return new KeyValuePair<bool, string>(ok, msg);
                });
            };
            Controls.Add(_btnStart);

            _btnRestart = CreateActionButton("重启服务", 146, 278, 118, 36,
                Color.White, Color.FromArgb(30, 41, 59), Color.FromArgb(203, 213, 225));
            _btnRestart.Click += delegate { RestartGateway(); };
            Controls.Add(_btnRestart);

            _btnStop = CreateActionButton("停止服务", 274, 278, 118, 36,
                Color.FromArgb(254, 242, 242), Color.FromArgb(220, 38, 38), Color.FromArgb(252, 165, 165));
            _btnStop.Click += delegate
            {
                RunActionAsync("停止服务", delegate
                {
                    string msg;
                    bool ok = GatewayEngine.StopService(_repoRoot, _settings.Port, out msg);
                    return new KeyValuePair<bool, string>(ok, msg);
                });
            };
            Controls.Add(_btnStop);

            _btnOpenWeb = CreateActionButton("打开 Web 面板", 402, 278, 152, 36,
                Color.FromArgb(22, 163, 74), Color.White, Color.FromArgb(22, 163, 74));
            _btnOpenWeb.Click += delegate { OpenDashboard(); };
            Controls.Add(_btnOpenWeb);

            // ===== Card 2: Settings =====
            Panel cardCfg = CreateCard(18, 326, 536, 186);
            Controls.Add(cardCfg);

            AddCardTitle(cardCfg, "启动配置（自动注入全套 11 项优化参数）");

            AddFieldLabel(cardCfg, "监听地址", 16, 40);
            _cboHost = new ComboBox();
            _cboHost.DropDownStyle = ComboBoxStyle.DropDown;
            _cboHost.Items.AddRange(new object[] { "127.0.0.1", "0.0.0.0" });
            _cboHost.Location = new Point(98, 40);
            _cboHost.Size = new Size(134, 25);
            cardCfg.Controls.Add(_cboHost);

            Label lblPort = new Label();
            lblPort.Text = "端口";
            lblPort.ForeColor = Color.FromArgb(100, 116, 139);
            lblPort.AutoSize = true;
            lblPort.Location = new Point(246, 43);
            cardCfg.Controls.Add(lblPort);

            _numPort = new NumericUpDown();
            _numPort.Minimum = 1024;
            _numPort.Maximum = 65535;
            _numPort.Value = 8790;
            _numPort.Location = new Point(284, 40);
            _numPort.Size = new Size(92, 25);
            cardCfg.Controls.Add(_numPort);

            _btnApplyNet = new Button();
            _btnApplyNet.Text = "保存并应用";
            _btnApplyNet.Size = new Size(116, 26);
            _btnApplyNet.Location = new Point(402, 39);
            _btnApplyNet.FlatStyle = FlatStyle.Flat;
            _btnApplyNet.BackColor = Color.FromArgb(241, 245, 249);
            _btnApplyNet.ForeColor = Color.FromArgb(15, 23, 42);
            _btnApplyNet.FlatAppearance.BorderColor = Color.FromArgb(203, 213, 225);
            _btnApplyNet.Cursor = Cursors.Hand;
            _btnApplyNet.Click += delegate { ApplyNetworkSettings(); };
            cardCfg.Controls.Add(_btnApplyNet);

            AddFieldLabel(cardCfg, "出口代理", 16, 74);
            _txtProxy = new TextBox();
            _txtProxy.Location = new Point(98, 74);
            _txtProxy.Size = new Size(236, 25);
            _txtProxy.Leave += delegate { SaveNetworkFieldsOnly(); };
            cardCfg.Controls.Add(_txtProxy);

            _lblProxyHint = new Label();
            _lblProxyHint.Font = new Font("Microsoft YaHei UI", 8.2f);
            _lblProxyHint.ForeColor = Color.FromArgb(100, 116, 139);
            _lblProxyHint.Location = new Point(342, 74);
            _lblProxyHint.Size = new Size(182, 24);
            _lblProxyHint.TextAlign = ContentAlignment.MiddleLeft;
            _lblProxyHint.AutoEllipsis = true;
            cardCfg.Controls.Add(_lblProxyHint);

            _chkBootAutoStart = new CheckBox();
            _chkBootAutoStart.Text = "开机自动启动（静默驻留托盘）";
            _chkBootAutoStart.AutoSize = true;
            _chkBootAutoStart.Location = new Point(16, 112);
            _chkBootAutoStart.ForeColor = Color.FromArgb(30, 41, 59);
            _chkBootAutoStart.CheckedChanged += delegate
            {
                if (_suppressUiEvents) return;
                try
                {
                    GatewayEngine.SetAutoStart(_chkBootAutoStart.Checked);
                    SetFooterSafe(_chkBootAutoStart.Checked ? "已开启开机自启（静默驻留系统托盘）" : "已关闭开机自启", false);
                }
                catch (Exception ex)
                {
                    SetFooterSafe("设置开机自启失败：" + ex.Message, true);
                }
            };
            cardCfg.Controls.Add(_chkBootAutoStart);

            _chkLaunchAutoStart = new CheckBox();
            _chkLaunchAutoStart.Text = "打开控制端时自动启动服务";
            _chkLaunchAutoStart.AutoSize = true;
            _chkLaunchAutoStart.Location = new Point(284, 112);
            _chkLaunchAutoStart.ForeColor = Color.FromArgb(30, 41, 59);
            _chkLaunchAutoStart.CheckedChanged += delegate
            {
                if (_suppressUiEvents) return;
                _settings.AutoStartServiceOnLaunch = _chkLaunchAutoStart.Checked;
                _settings.Save(_settingsPath);
            };
            cardCfg.Controls.Add(_chkLaunchAutoStart);

            AddFieldLabel(cardCfg, "关闭窗口", 16, 146);
            _cboCloseBehavior = new ComboBox();
            _cboCloseBehavior.DropDownStyle = ComboBoxStyle.DropDownList;
            _cboCloseBehavior.Items.AddRange(new object[]
            {
                "每次询问",
                "最小化到系统托盘（服务继续运行）",
                "退出控制端（服务继续后台运行）",
                "停止服务并完全退出"
            });
            _cboCloseBehavior.Location = new Point(98, 146);
            _cboCloseBehavior.Size = new Size(278, 25);
            _cboCloseBehavior.SelectedIndexChanged += delegate
            {
                if (_suppressUiEvents) return;
                string[] keys = new string[] { "ask", "tray", "exit_keep", "exit_stop" };
                int idx = _cboCloseBehavior.SelectedIndex;
                if (idx >= 0 && idx < keys.Length)
                {
                    _settings.CloseBehavior = keys[idx];
                    _settings.Save(_settingsPath);
                }
            };
            cardCfg.Controls.Add(_cboCloseBehavior);

            // ===== Footer Bar =====
            _lblFooterMsg = new Label();
            _lblFooterMsg.Text = "初始化中...";
            _lblFooterMsg.Font = new Font("Microsoft YaHei UI", 8.2f);
            _lblFooterMsg.ForeColor = Color.FromArgb(100, 116, 139);
            _lblFooterMsg.Location = new Point(18, 524);
            _lblFooterMsg.Size = new Size(310, 24);
            _lblFooterMsg.TextAlign = ContentAlignment.MiddleLeft;
            _lblFooterMsg.AutoEllipsis = true;
            Controls.Add(_lblFooterMsg);

            AddFooterLink("查看日志", 336, 527, delegate { OpenLogFile(); });
            AddFooterLink("日志目录", 398, 527, delegate { OpenFolder(Path.Combine(_repoRoot, "logs")); });
            AddFooterLink("项目目录", 460, 527, delegate { OpenFolder(_repoRoot); });
            AddFooterLink("刷新", 522, 527, delegate { TriggerRefresh(true); });

            AutoScaleDimensions = new SizeF(96f, 96f);
            AutoScaleMode = AutoScaleMode.Dpi;
            ResumeLayout(false);
            PerformLayout();
        }

        private Panel CreateCard(int x, int y, int w, int h)
        {
            Panel p = new Panel();
            p.BackColor = Color.White;
            p.Location = new Point(x, y);
            p.Size = new Size(w, h);
            p.Paint += delegate(object s, PaintEventArgs pe)
            {
                using (Pen pen = new Pen(Color.FromArgb(226, 232, 240)))
                {
                    pe.Graphics.DrawRectangle(pen, 0, 0, p.Width - 1, p.Height - 1);
                }
            };
            return p;
        }

        private void AddCardTitle(Panel card, string title)
        {
            Label lbl = new Label();
            lbl.Text = title;
            lbl.Font = new Font("Microsoft YaHei UI", 9.2f, FontStyle.Bold);
            lbl.ForeColor = Color.FromArgb(15, 23, 42);
            lbl.AutoSize = true;
            lbl.Location = new Point(16, 12);
            card.Controls.Add(lbl);
        }

        private void AddFieldLabel(Panel card, string text, int x, int y)
        {
            Label lbl = new Label();
            lbl.Text = text;
            lbl.ForeColor = Color.FromArgb(100, 116, 139);
            lbl.AutoSize = true;
            lbl.Location = new Point(x, y + 3);
            card.Controls.Add(lbl);
        }

        private Label AddValueLabel(Panel card, string text, int x, int y, int w)
        {
            Label lbl = new Label();
            lbl.Text = text;
            lbl.ForeColor = Color.FromArgb(15, 23, 42);
            lbl.Location = new Point(x, y);
            lbl.Size = new Size(w, 24);
            lbl.TextAlign = ContentAlignment.MiddleLeft;
            lbl.AutoEllipsis = true;
            card.Controls.Add(lbl);
            return lbl;
        }

        private void StyleButton(Button btn, bool enabled, Color activeBack, Color activeFore, Color activeBorder)
        {
            btn.Enabled = enabled;
            if (enabled)
            {
                btn.BackColor = activeBack;
                btn.ForeColor = activeFore;
                btn.FlatAppearance.BorderColor = activeBorder;
            }
            else
            {
                btn.BackColor = Color.FromArgb(241, 245, 249);
                btn.ForeColor = Color.FromArgb(148, 163, 184);
                btn.FlatAppearance.BorderColor = Color.FromArgb(226, 232, 240);
            }
        }

        private Button CreateActionButton(string text, int x, int y, int w, int h,
            Color back, Color fore, Color border)
        {
            Button btn = new Button();
            btn.Text = text;
            btn.Font = new Font("Microsoft YaHei UI", 9.2f, FontStyle.Bold);
            btn.Location = new Point(x, y);
            btn.Size = new Size(w, h);
            btn.FlatStyle = FlatStyle.Flat;
            btn.BackColor = back;
            btn.ForeColor = fore;
            btn.FlatAppearance.BorderColor = border;
            btn.FlatAppearance.BorderSize = 1;
            btn.Cursor = Cursors.Hand;
            return btn;
        }

        private void AddFooterLink(string text, int x, int y, Action onClick)
        {
            LinkLabel lnk = new LinkLabel();
            lnk.Text = text;
            lnk.Font = new Font("Microsoft YaHei UI", 8.2f);
            lnk.LinkColor = Color.FromArgb(71, 85, 105);
            lnk.ActiveLinkColor = Color.FromArgb(37, 99, 235);
            lnk.LinkBehavior = LinkBehavior.HoverUnderline;
            lnk.AutoSize = true;
            lnk.Location = new Point(x, y);
            lnk.Click += delegate { onClick(); };
            Controls.Add(lnk);
        }

        private void InitializeTray()
        {
            ContextMenuStrip menu = new ContextMenuStrip();

            _mnuStatusHeader = new ToolStripMenuItem("Qoder2API Hub · 检测中...");
            _mnuStatusHeader.Enabled = false;
            menu.Items.Add(_mnuStatusHeader);
            menu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem mnuShow = new ToolStripMenuItem("显示主窗口");
            mnuShow.Font = new Font(mnuShow.Font, FontStyle.Bold);
            mnuShow.Click += delegate { ShowFromTray(); };
            menu.Items.Add(mnuShow);

            _mnuOpenWeb = new ToolStripMenuItem("打开 Web 管理面板");
            _mnuOpenWeb.Click += delegate { OpenDashboard(); };
            menu.Items.Add(_mnuOpenWeb);

            ToolStripMenuItem mnuCopy = new ToolStripMenuItem("复制 API 地址 (/v1)");
            mnuCopy.Click += delegate { CopyApiUrl(); };
            menu.Items.Add(mnuCopy);

            menu.Items.Add(new ToolStripSeparator());

            _mnuStart = new ToolStripMenuItem("启动服务");
            _mnuStart.Click += delegate { _btnStart.PerformClick(); };
            menu.Items.Add(_mnuStart);

            _mnuRestart = new ToolStripMenuItem("重启服务");
            _mnuRestart.Click += delegate { RestartGateway(); };
            menu.Items.Add(_mnuRestart);

            _mnuStop = new ToolStripMenuItem("停止服务");
            _mnuStop.Click += delegate { _btnStop.PerformClick(); };
            menu.Items.Add(_mnuStop);

            ToolStripMenuItem mnuLogs = new ToolStripMenuItem("查看运行日志");
            mnuLogs.Click += delegate { OpenLogFile(); };
            menu.Items.Add(mnuLogs);

            menu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem mnuExitKeep = new ToolStripMenuItem("退出控制端（保持服务运行）");
            mnuExitKeep.Click += delegate { ExitApp(false); };
            menu.Items.Add(mnuExitKeep);

            ToolStripMenuItem mnuExitStop = new ToolStripMenuItem("停止服务并完全退出");
            mnuExitStop.Click += delegate { ExitApp(true); };
            menu.Items.Add(mnuExitStop);

            _trayIcon = new NotifyIcon();
            _trayIcon.Text = "Qoder2API Hub";
            _trayIcon.ContextMenuStrip = menu;
            _trayIcon.Visible = true;
            _trayIcon.DoubleClick += delegate { ShowFromTray(); };
            UpdateTrayIcon("idle", Color.FromArgb(148, 163, 184));
        }

        private void UpdateTrayIcon(string key, Color dotColor)
        {
            if (_trayIcon == null || _trayStateKey == key) return;
            _trayStateKey = key;
            IntPtr newHicon;
            Icon newIcon = GatewayEngine.CreateStatusTrayIcon(dotColor, out newHicon);
            Icon oldIcon = _trayIcon.Icon;
            IntPtr oldHicon = _currentTrayHicon;
            _trayIcon.Icon = newIcon;
            _currentTrayHicon = newHicon;
            if (oldIcon != null)
            {
                try { oldIcon.Dispose(); } catch { }
            }
            if (oldHicon != IntPtr.Zero)
            {
                NativeMethods.DestroyIcon(oldHicon);
            }
        }

        private void LoadSettingsToUi()
        {
            _suppressUiEvents = true;
            try
            {
                _cboHost.Text = string.IsNullOrEmpty(_settings.Host) ? "127.0.0.1" : _settings.Host;
                int port = _settings.Port;
                if (port < (int)_numPort.Minimum || port > (int)_numPort.Maximum) port = 8790;
                _numPort.Value = port;
                _txtProxy.Text = _settings.Proxy ?? "";

                string inherited = GatewayEngine.DetectInheritedProxy();
                _lblProxyHint.Text = string.IsNullOrEmpty(inherited)
                    ? "留空 = 直连"
                    : "留空继承 " + inherited.Replace("http://", "").Replace("https://", "");

                _chkBootAutoStart.Checked = GatewayEngine.IsAutoStartEnabled();
                _chkLaunchAutoStart.Checked = _settings.AutoStartServiceOnLaunch;

                int cbIdx = 0;
                if (_settings.CloseBehavior == "tray") cbIdx = 1;
                else if (_settings.CloseBehavior == "exit_keep") cbIdx = 2;
                else if (_settings.CloseBehavior == "exit_stop") cbIdx = 3;
                _cboCloseBehavior.SelectedIndex = cbIdx;
            }
            finally
            {
                _suppressUiEvents = false;
            }
        }

        private void SaveNetworkFieldsOnly()
        {
            string h = (_cboHost.Text ?? "").Trim();
            if (string.IsNullOrEmpty(h)) h = "127.0.0.1";
            _settings.Host = h;
            _settings.Port = (int)_numPort.Value;
            _settings.Proxy = (_txtProxy.Text ?? "").Trim();
            _settings.Save(_settingsPath);
        }

        private void ApplyNetworkSettings()
        {
            int oldPort = _settings.Port;
            string oldHost = _settings.Host;
            string oldProxy = _settings.Proxy ?? "";
            SaveNetworkFieldsOnly();

            bool changed = (oldPort != _settings.Port)
                || !string.Equals(oldHost, _settings.Host, StringComparison.OrdinalIgnoreCase)
                || !string.Equals(oldProxy, _settings.Proxy ?? "", StringComparison.OrdinalIgnoreCase);

            if (_lastSnap != null && _lastSnap.Running && changed)
            {
                RestartGateway();
            }
            else if (_lastSnap != null && _lastSnap.Running)
            {
                SetFooterSafe("配置已保存（未变更，无需重启）", false);
            }
            else
            {
                SetFooterSafe("配置已保存，下次启动将生效", false);
                TriggerRefresh(false);
            }
        }

        private void RestartGateway()
        {
            SaveNetworkFieldsOnly();
            RunActionAsync("重启服务", delegate
            {
                string stopMsg;
                int stopPort = (_lastSnap != null && _lastSnap.RunningPort > 0) ? _lastSnap.RunningPort : _settings.Port;
                if (!GatewayEngine.StopService(_repoRoot, stopPort, out stopMsg))
                {
                    return new KeyValuePair<bool, string>(false, stopMsg);
                }
                Thread.Sleep(300);
                string startMsg;
                bool ok = GatewayEngine.StartService(_repoRoot, _settings, out startMsg);
                return new KeyValuePair<bool, string>(ok, startMsg);
            });
        }

        private void RunActionAsync(string label, Func<KeyValuePair<bool, string>> work)
        {
            if (_isBusy) return;
            _isBusy = true;
            SetBusyUi(label + "...");
            UpdateTrayIcon("busy", Color.FromArgb(245, 158, 11));

            ThreadPool.QueueUserWorkItem(delegate
            {
                KeyValuePair<bool, string> res;
                try
                {
                    res = work();
                }
                catch (Exception ex)
                {
                    res = new KeyValuePair<bool, string>(false, ex.Message);
                }

                ServiceSnapshot snap = GatewayEngine.Inspect(_repoRoot, _settings.Port);
                BeginInvoke(new Action(delegate
                {
                    _isBusy = false;
                    ApplySnapshot(snap);
                    SetFooter(res.Value, !res.Key);
                }));
            });
        }

        private void SetBusyUi(string statusText)
        {
            _lblStatusPill.Text = "● " + statusText;
            _lblStatusPill.BackColor = Color.FromArgb(254, 243, 199);
            _lblStatusPill.ForeColor = Color.FromArgb(180, 83, 9);
            StyleButton(_btnStart, false, Color.FromArgb(37, 99, 235), Color.White, Color.FromArgb(37, 99, 235));
            StyleButton(_btnRestart, false, Color.White, Color.FromArgb(30, 41, 59), Color.FromArgb(203, 213, 225));
            StyleButton(_btnStop, false, Color.FromArgb(254, 242, 242), Color.FromArgb(220, 38, 38), Color.FromArgb(252, 165, 165));
            _btnApplyNet.Enabled = false;
            SetFooter(statusText, false);
        }

        private void TriggerRefresh(bool announce)
        {
            if (_isBusy) return;
            if (Interlocked.CompareExchange(ref _pollInFlight, 1, 0) != 0) return;

            // Slow down polling when hidden in tray to keep overhead near zero.
            _pollTimer.Interval = Visible ? 2500 : 8000;

            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    ServiceSnapshot snap = GatewayEngine.Inspect(_repoRoot, _settings.Port);
                    ApplySnapshotSafe(snap);
                    if (announce)
                    {
                        SetFooterSafe("状态已刷新 (" + DateTime.Now.ToString("HH:mm:ss") + ")", false);
                    }
                }
                finally
                {
                    Interlocked.Exchange(ref _pollInFlight, 0);
                }
            });
        }

        private void ApplySnapshotSafe(ServiceSnapshot snap)
        {
            if (IsDisposed) return;
            try
            {
                BeginInvoke(new Action(delegate { ApplySnapshot(snap); }));
            }
            catch
            {
            }
        }

        private void ApplySnapshot(ServiceSnapshot snap)
        {
            if (IsDisposed || snap == null) return;
            _lastSnap = snap;

            int activePort = snap.Running ? snap.RunningPort : _settings.Port;
            string dashUrl = "http://127.0.0.1:" + activePort + "/";
            _lnkDashboard.Text = dashUrl;

            if (!_isBusy)
            {
                _btnApplyNet.Enabled = true;
                if (snap.Running && snap.Healthy)
                {
                    _lblStatusPill.Text = "● 运行中";
                    _lblStatusPill.BackColor = Color.FromArgb(220, 252, 231);
                    _lblStatusPill.ForeColor = Color.FromArgb(21, 128, 61);
                    StyleButton(_btnStart, false, Color.FromArgb(37, 99, 235), Color.White, Color.FromArgb(37, 99, 235));
                    StyleButton(_btnRestart, true, Color.White, Color.FromArgb(30, 41, 59), Color.FromArgb(203, 213, 225));
                    StyleButton(_btnStop, true, Color.FromArgb(254, 242, 242), Color.FromArgb(220, 38, 38), Color.FromArgb(252, 165, 165));
                    StyleButton(_btnOpenWeb, true, Color.FromArgb(22, 163, 74), Color.White, Color.FromArgb(22, 163, 74));
                    UpdateTrayIcon("running", Color.FromArgb(34, 197, 94));
                    string tip = "Qoder2API Hub · 运行中 (127.0.0.1:" + activePort + ")";
                    _trayIcon.Text = tip.Length > 63 ? tip.Substring(0, 63) : tip;
                    _mnuStatusHeader.Text = "运行中 · PID " + snap.Pid + " · 端口 " + activePort;
                }
                else if (snap.Running)
                {
                    _lblStatusPill.Text = "● 启动/响应异常";
                    _lblStatusPill.BackColor = Color.FromArgb(254, 243, 199);
                    _lblStatusPill.ForeColor = Color.FromArgb(180, 83, 9);
                    StyleButton(_btnStart, false, Color.FromArgb(37, 99, 235), Color.White, Color.FromArgb(37, 99, 235));
                    StyleButton(_btnRestart, true, Color.White, Color.FromArgb(30, 41, 59), Color.FromArgb(203, 213, 225));
                    StyleButton(_btnStop, true, Color.FromArgb(254, 242, 242), Color.FromArgb(220, 38, 38), Color.FromArgb(252, 165, 165));
                    StyleButton(_btnOpenWeb, true, Color.FromArgb(22, 163, 74), Color.White, Color.FromArgb(22, 163, 74));
                    UpdateTrayIcon("warn", Color.FromArgb(245, 158, 11));
                    _trayIcon.Text = "Qoder2API Hub · 响应异常";
                    _mnuStatusHeader.Text = "异常 · PID " + snap.Pid;
                }
                else
                {
                    _lblStatusPill.Text = "● 已停止";
                    _lblStatusPill.BackColor = Color.FromArgb(241, 245, 249);
                    _lblStatusPill.ForeColor = Color.FromArgb(100, 116, 139);
                    StyleButton(_btnStart, true, Color.FromArgb(37, 99, 235), Color.White, Color.FromArgb(37, 99, 235));
                    StyleButton(_btnRestart, true, Color.White, Color.FromArgb(30, 41, 59), Color.FromArgb(203, 213, 225));
                    StyleButton(_btnStop, false, Color.FromArgb(254, 242, 242), Color.FromArgb(220, 38, 38), Color.FromArgb(252, 165, 165));
                    StyleButton(_btnOpenWeb, false, Color.FromArgb(22, 163, 74), Color.White, Color.FromArgb(22, 163, 74));
                    UpdateTrayIcon("stopped", Color.FromArgb(148, 163, 184));
                    _trayIcon.Text = "Qoder2API Hub · 已停止";
                    _mnuStatusHeader.Text = "已停止 · 端口 " + _settings.Port;
                }

                _mnuStart.Enabled = _btnStart.Enabled;
                _mnuRestart.Enabled = _btnRestart.Enabled;
                _mnuStop.Enabled = _btnStop.Enabled;
                _mnuOpenWeb.Enabled = _btnOpenWeb.Enabled;
            }

            if (snap.Running && snap.Healthy)
            {
                _lblVersion.Text = "桌面托盘控制端 · v" + (string.IsNullOrEmpty(snap.Version) ? "1.10.4" : snap.Version);
                string pidText = "PID " + snap.Pid + " · 端口 " + snap.RunningPort;
                if (!string.IsNullOrEmpty(snap.StartedIso)) pidText += " · 启动于 " + snap.StartedIso;
                if (snap.PortMismatch) pidText += "（与配置端口不同）";
                _lblPidInfo.Text = pidText;

                string proxyStr = snap.ProxyEnabled ? "代理已启用" : "直连模式";
                string gw = string.IsNullOrEmpty(snap.IntlGateway) ? "" : " · " + snap.IntlGateway.Replace("https://", "");
                _lblAccountNet.Text = string.Format("{0} · {1}/{2} 账号就绪 · {3}{4}",
                    string.IsNullOrEmpty(snap.Realm) ? "INTL" : snap.Realm,
                    snap.AccountsReady, snap.Accounts, proxyStr, gw);

                string umidStr = snap.NativeUmidActive ? "原生 UMID" : "回退 UMID";
                _lblProtocol.Text = string.Format("CLI {0} ({1} / {2}) · {3}",
                    string.IsNullOrEmpty(snap.CosyVersion) ? "-" : snap.CosyVersion,
                    string.IsNullOrEmpty(snap.CosyProfile) ? "modern" : snap.CosyProfile,
                    string.IsNullOrEmpty(snap.CosyUserAgent) ? "-" : snap.CosyUserAgent,
                    umidStr);

                int riskTotal = snap.RiskQueue + snap.RiskRate + snap.RiskRejected + snap.RiskQuota;
                _lblPoolRisk.Text = string.Format("连接池 命中 {0} / 归还 {1} · 风控 {2} (限流 {3} / 额度 {4})",
                    snap.PoolHits, snap.PoolReturned, riskTotal, snap.RiskRate, snap.RiskQuota);
            }
            else if (snap.Running)
            {
                _lblPidInfo.Text = "PID " + snap.Pid + " 存活，但 /health 暂未返回正常响应";
                _lblAccountNet.Text = string.IsNullOrEmpty(snap.HealthError) ? "-" : snap.HealthError;
                _lblProtocol.Text = "-";
                _lblPoolRisk.Text = "-";
            }
            else
            {
                _lblPidInfo.Text = "后台网关未运行";
                string p = !string.IsNullOrEmpty(_settings.Proxy) ? _settings.Proxy : GatewayEngine.DetectInheritedProxy();
                _lblAccountNet.Text = string.IsNullOrEmpty(p) ? "网络：直连" : "将继承代理：" + p;
                _lblProtocol.Text = "启动时自动启用 CLI 1.1.104 (modern) + 原生 UMID";
                _lblPoolRisk.Text = "启动后将在此展示连接池复用与风控计数";
            }
        }

        private void SetFooterSafe(string msg, bool isError)
        {
            if (IsDisposed) return;
            try
            {
                BeginInvoke(new Action(delegate { SetFooter(msg, isError); }));
            }
            catch
            {
            }
        }

        private void SetFooter(string msg, bool isError)
        {
            _lblFooterMsg.Text = msg ?? "";
            _lblFooterMsg.ForeColor = isError
                ? Color.FromArgb(220, 38, 38)
                : Color.FromArgb(100, 116, 139);
        }

        private void OpenDashboard()
        {
            int port = (_lastSnap != null && _lastSnap.Running) ? _lastSnap.RunningPort : _settings.Port;
            string url = "http://127.0.0.1:" + port + "/";
            try
            {
                Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
            }
            catch (Exception ex)
            {
                SetFooter("打开浏览器失败：" + ex.Message, true);
            }
        }

        private void CopyApiUrl()
        {
            int port = (_lastSnap != null && _lastSnap.Running) ? _lastSnap.RunningPort : _settings.Port;
            string apiUrl = "http://127.0.0.1:" + port + "/v1";
            try
            {
                Clipboard.SetText(apiUrl);
                SetFooter("已复制 API 地址：" + apiUrl, false);
            }
            catch (Exception ex)
            {
                SetFooter("复制失败：" + ex.Message, true);
            }
        }

        private void OpenLogFile()
        {
            string logPath = Path.Combine(Path.Combine(_repoRoot, "logs"), "gateway.log");
            if (!File.Exists(logPath))
            {
                OpenFolder(Path.Combine(_repoRoot, "logs"));
                return;
            }
            try
            {
                Process.Start(new ProcessStartInfo(logPath) { UseShellExecute = true });
            }
            catch (Exception ex)
            {
                SetFooter("无法打开日志：" + ex.Message, true);
            }
        }

        private void OpenFolder(string path)
        {
            try
            {
                if (!Directory.Exists(path)) Directory.CreateDirectory(path);
                Process.Start(new ProcessStartInfo("explorer.exe", "\"" + path + "\"") { UseShellExecute = true });
            }
            catch (Exception ex)
            {
                SetFooter("无法打开目录：" + ex.Message, true);
            }
        }

        public void ShowFromTray()
        {
            if (IsDisposed) return;
            ShowInTaskbar = true;
            Show();
            if (WindowState == FormWindowState.Minimized)
            {
                WindowState = FormWindowState.Normal;
            }
            Activate();
            NativeMethods.SetForegroundWindow(Handle);
            TriggerRefresh(false);
        }

        private void MinimizeToTray()
        {
            Hide();
            ShowInTaskbar = false;
            _pollTimer.Interval = 8000;
            if (!_settings.TrayHintShown && _trayIcon != null)
            {
                _settings.TrayHintShown = true;
                _settings.Save(_settingsPath);
                _trayIcon.ShowBalloonTip(2500, "Qoder2API Hub",
                    "已最小化到系统托盘，后台服务继续运行。双击托盘图标可重新打开。",
                    ToolTipIcon.Info);
            }
        }

        private void ExitApp(bool stopServiceFirst)
        {
            if (stopServiceFirst)
            {
                string msg;
                int port = (_lastSnap != null && _lastSnap.RunningPort > 0) ? _lastSnap.RunningPort : _settings.Port;
                GatewayEngine.StopService(_repoRoot, port, out msg);
            }
            _allowClose = true;
            Close();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!_allowClose && e.CloseReason == CloseReason.UserClosing)
            {
                string action = _settings.CloseBehavior;
                if (action == "ask")
                {
                    using (CloseActionDialog dlg = new CloseActionDialog())
                    {
                        if (dlg.ShowDialog(this) != DialogResult.OK)
                        {
                            e.Cancel = true;
                            return;
                        }
                        action = dlg.SelectedAction;
                        if (dlg.RememberChoice)
                        {
                            _settings.CloseBehavior = action;
                            _settings.Save(_settingsPath);
                            LoadSettingsToUi();
                        }
                    }
                }

                if (action == "tray")
                {
                    e.Cancel = true;
                    MinimizeToTray();
                    return;
                }
                if (action == "exit_stop")
                {
                    string msg;
                    int port = (_lastSnap != null && _lastSnap.RunningPort > 0) ? _lastSnap.RunningPort : _settings.Port;
                    GatewayEngine.StopService(_repoRoot, port, out msg);
                }
            }

            if (_pollTimer != null)
            {
                _pollTimer.Stop();
                _pollTimer.Dispose();
            }
            if (_trayIcon != null)
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            if (_currentTrayHicon != IntPtr.Zero)
            {
                NativeMethods.DestroyIcon(_currentTrayHicon);
                _currentTrayHicon = IntPtr.Zero;
            }
            base.OnFormClosing(e);
        }
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            NativeMethods.EnableDpiAwareness();

            bool startSilent = false;
            bool forceAutoStart = false;
            bool noAutoStart = false;
            bool selfTest = false;
            int testPort = 0;
            int lifecyclePort = 0;

            for (int i = 0; i < args.Length; i++)
            {
                string a = (args[i] ?? "").Trim().ToLowerInvariant();
                if (a == "--silent" || a == "--tray") startSilent = true;
                else if (a == "--autostart") forceAutoStart = true;
                else if (a == "--no-autostart") noAutoStart = true;
                else if (a == "--self-test") selfTest = true;
                else if (a == "--test-port" && i + 1 < args.Length)
                {
                    int.TryParse(args[++i], out testPort);
                }
                else if (a == "--test-lifecycle" && i + 1 < args.Length)
                {
                    int.TryParse(args[++i], out lifecyclePort);
                }
            }

            string repoRoot = GatewayEngine.ResolveRepoRoot();
            string repoHash = GatewayEngine.ComputeShortHash(repoRoot);
            string settingsPath = LauncherSettings.GetSettingsPath(repoHash);
            LauncherSettings settings = LauncherSettings.Load(settingsPath);

            if (selfTest)
            {
                return RunSelfTest(repoRoot, settingsPath, settings, testPort, lifecyclePort);
            }

            string mutexName = "Local\\Qoder2APIHub_Single_" + repoHash;
            string wakeName = "Local\\Qoder2APIHub_Wake_" + repoHash;

            bool createdNew;
            using (Mutex mutex = new Mutex(true, mutexName, out createdNew))
            {
                if (!createdNew)
                {
                    try
                    {
                        using (EventWaitHandle wake = EventWaitHandle.OpenExisting(wakeName))
                        {
                            wake.Set();
                        }
                    }
                    catch
                    {
                    }
                    return 0;
                }

                EventWaitHandle wakeEvent = new EventWaitHandle(false, EventResetMode.AutoReset, wakeName);
                ManualResetEvent exitEvent = new ManualResetEvent(false);

                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);

                MainForm form = new MainForm(repoRoot, settingsPath, settings,
                    startSilent, forceAutoStart, noAutoStart);

                Thread wakeThread = new Thread(new ThreadStart(delegate
                {
                    WaitHandle[] handles = new WaitHandle[] { wakeEvent, exitEvent };
                    while (true)
                    {
                        int signaled = WaitHandle.WaitAny(handles);
                        if (signaled == 1) break;
                        if (signaled == 0 && !form.IsDisposed)
                        {
                            try
                            {
                                form.BeginInvoke(new Action(delegate { form.ShowFromTray(); }));
                            }
                            catch
                            {
                            }
                        }
                    }
                }));
                wakeThread.IsBackground = true;
                wakeThread.Start();

                try
                {
                    Application.Run(form);
                }
                finally
                {
                    exitEvent.Set();
                    try { wakeThread.Join(500); } catch { }
                    wakeEvent.Close();
                    exitEvent.Close();
                }
            }
            return 0;
        }

        private static int RunSelfTest(string repoRoot, string settingsPath, LauncherSettings settings, int testPort, int lifecyclePort)
        {
            StringBuilder report = new StringBuilder();
            bool ok = true;

            string script = Path.Combine(repoRoot, "qoder_proxy.py");
            bool hasScript = File.Exists(script);
            if (!hasScript) ok = false;
            report.AppendLine("repo_root=" + repoRoot);
            report.AppendLine("has_qoder_proxy=" + hasScript);

            string pyExe = GatewayEngine.ResolvePythonExecutable(repoRoot);
            if (string.IsNullOrEmpty(pyExe)) ok = false;
            report.AppendLine("python_exe=" + (pyExe ?? "<none>"));

            SortedDictionary<string, string> env = GatewayEngine.BuildCleanEnvironment(repoRoot, settings.Proxy);
            bool hasAllDefaults = true;
            for (int i = 0; i < GatewayEngine.OptimizedDefaults.Length; i++)
            {
                if (!env.ContainsKey(GatewayEngine.OptimizedDefaults[i].Key))
                {
                    hasAllDefaults = false;
                    ok = false;
                }
            }
            report.AppendLine("optimized_defaults_present=" + hasAllDefaults);
            report.AppendLine("inherited_proxy=" + GatewayEngine.DetectInheritedProxy());
            report.AppendLine("settings_path=" + settingsPath);

            int probePort = testPort > 0 ? testPort : settings.Port;
            ServiceSnapshot snap = GatewayEngine.Inspect(repoRoot, probePort);
            report.AppendLine("inspect_port=" + probePort);
            report.AppendLine("inspect_running=" + snap.Running);
            report.AppendLine("inspect_healthy=" + snap.Healthy);
            report.AppendLine("inspect_pid=" + snap.Pid);
            report.AppendLine("inspect_cosy=" + (snap.CosyVersion ?? "") + "/" + (snap.CosyProfile ?? ""));

            if (lifecyclePort > 0)
            {
                LauncherSettings tmpCfg = new LauncherSettings();
                tmpCfg.Host = "127.0.0.1";
                tmpCfg.Port = lifecyclePort;
                tmpCfg.Proxy = settings.Proxy;

                string startMsg;
                bool started = GatewayEngine.StartService(repoRoot, tmpCfg, out startMsg);
                report.AppendLine("lifecycle_start_ok=" + started + " (" + startMsg + ")");
                if (!started) ok = false;

                ServiceSnapshot mid = GatewayEngine.Inspect(repoRoot, lifecyclePort);
                report.AppendLine("lifecycle_mid_running=" + mid.Running + " healthy=" + mid.Healthy + " pid=" + mid.Pid);
                if (!mid.Running || !mid.Healthy) ok = false;

                string stopMsg;
                bool stopped = GatewayEngine.StopService(repoRoot, lifecyclePort, out stopMsg);
                report.AppendLine("lifecycle_stop_ok=" + stopped + " (" + stopMsg + ")");
                if (!stopped) ok = false;

                ServiceSnapshot after = GatewayEngine.Inspect(repoRoot, lifecyclePort);
                report.AppendLine("lifecycle_after_running=" + after.Running);
                if (after.Running) ok = false;
            }

            // Verify tray icon creation & HICON cleanup
            IntPtr hIcon = IntPtr.Zero;
            using (Icon ic = GatewayEngine.CreateStatusTrayIcon(Color.FromArgb(34, 197, 94), out hIcon))
            {
                if (ic == null || hIcon == IntPtr.Zero) ok = false;
            }
            if (hIcon != IntPtr.Zero) NativeMethods.DestroyIcon(hIcon);
            report.AppendLine("tray_icon_ok=" + (hIcon != IntPtr.Zero));
            report.AppendLine("self_test_ok=" + ok);

            string outFile = Path.Combine(Path.GetTempPath(), "qoder2apihub-selftest.txt");
            File.WriteAllText(outFile, report.ToString(), new UTF8Encoding(false));
            return ok ? 0 : 1;
        }
    }
}

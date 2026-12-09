// qoder2api - Single-File Windows Installer (WinForms, .NET Framework 4.x csc.exe)
// Embeds the full portable bundle + official Python embeddable runtime as qoder2api.Payload.zip.
// Zero external SDKs, zero UAC prompt (per-user %LocalAppData%\qoder2api default), upgrade-safe.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.IO.Compression;
using System.Management;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("qoder2api Setup")]
[assembly: AssemblyDescription("qoder2api All-in-One Windows Installer (Bundled Python Runtime)")]
[assembly: AssemblyCompany("qoder2api")]
[assembly: AssemblyProduct("qoder2api")]
[assembly: AssemblyVersion("1.1.11.0")]
[assembly: AssemblyFileVersion("1.1.11.0")]

namespace qoder2apiSetup
{
    internal static class Native
    {
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19;
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWA_CAPTION_COLOR = 35;
        public const int DWMWCP_ROUND = 2;

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("uxtheme.dll", CharSet = CharSet.Unicode)]
        private static extern int SetWindowTheme(IntPtr hwnd, string subAppName, string subIdList);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        private static extern uint GetDpiForSystem();

        [DllImport("user32.dll")]
        private static extern uint GetDpiForWindow(IntPtr hwnd);

        [DllImport("shcore.dll")]
        private static extern int SetProcessDpiAwareness(int value);

        [DllImport("shell32.dll")]
        private static extern void SHChangeNotify(uint wEventId, uint uFlags, IntPtr dwItem1, IntPtr dwItem2);

        public static void NotifyShellIconsChanged()
        {
            try { SHChangeNotify(0x08000000u, 0x0000u, IntPtr.Zero, IntPtr.Zero); } catch { }
        }

        public static void EnableDpiAwareness()
        {
            try { SetProcessDpiAwareness(2); return; } catch { }
            try { SetProcessDPIAware(); } catch { }
        }

        public static float GetDpiScale(IntPtr hwnd)
        {
            try
            {
                uint dpi = hwnd != IntPtr.Zero ? GetDpiForWindow(hwnd) : GetDpiForSystem();
                if (dpi >= 96 && dpi <= 480) return dpi / 96.0f;
            }
            catch { }
            try
            {
                using (Graphics g = Graphics.FromHwnd(IntPtr.Zero))
                {
                    if (g.DpiX >= 96f && g.DpiX <= 480f) return g.DpiX / 96.0f;
                }
            }
            catch { }
            return 1.0f;
        }

        public static void ApplyDarkTitleBar(IntPtr hwnd, Color captionColor, Color borderColor)
        {
            if (hwnd == IntPtr.Zero) return;
            try
            {
                int dark = 1;
                if (DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int)) != 0)
                {
                    DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, ref dark, sizeof(int));
                }
            }
            catch { }
            try
            {
                int corner = DWMWCP_ROUND;
                DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ref corner, sizeof(int));
            }
            catch { }
            try
            {
                int capRef = ColorTranslator.ToWin32(captionColor);
                DwmSetWindowAttribute(hwnd, DWMWA_CAPTION_COLOR, ref capRef, sizeof(int));
            }
            catch { }
            try
            {
                int bdrRef = ColorTranslator.ToWin32(borderColor);
                DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ref bdrRef, sizeof(int));
            }
            catch { }
        }

        public static void EnableDarkScrollbar(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return;
            try { SetWindowTheme(hwnd, "DarkMode_Explorer", null); } catch { }
        }
    }

    internal sealed class InstallOptions
    {
        public string InstallDir = DefaultInstallDir();
        public string PanelPassword = "";
        public bool CreateDesktopShortcut = true;
        public bool CreateStartMenuShortcut = true;
        public bool LaunchAfterInstall = true;
        public bool RegisterUninstall = true;
        public int WaitPid = 0;
        public string LaunchArgs = "";
        public string StatusFile = "";
        public List<string> SilentLogs = null;
        public bool DidRollback = false;
        public bool StatusWritten = false;

        public static string DefaultInstallDir()
        {
            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            return Path.Combine(localApp, "qoder2api");
        }
    }

    internal static class InstallerCore
    {
        public const string PayloadResourceName = "qoder2api.Payload.zip";
        private const string UninstallRegPath = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\qoder2api";

        public static string AppVersion
        {
            get
            {
                try
                {
                    object[] attrs = Assembly.GetExecutingAssembly().GetCustomAttributes(typeof(AssemblyFileVersionAttribute), false);
                    if (attrs != null && attrs.Length > 0)
                    {
                        string v = ((AssemblyFileVersionAttribute)attrs[0]).Version ?? "1.1.4.0";
                        if (v.EndsWith(".0", StringComparison.Ordinal) && v.Split('.').Length == 4)
                            return v.Substring(0, v.Length - 2);
                        return v;
                    }
                }
                catch { }
                return "1.1.4";
            }
        }

        public static bool HasExistingPanelPassword(string installDir)
        {
            try
            {
                string settingsPath = Path.Combine(installDir, "accounts", "settings.json");
                if (!File.Exists(settingsPath)) return false;
                string txt = File.ReadAllText(settingsPath, Encoding.UTF8);
                // Legacy default password must NOT count as a configured user password.
                if (Regex.IsMatch(txt, "\"panel_password_default\"\\s*:\\s*true\\b", RegexOptions.IgnoreCase))
                    return false;
                int idx = txt.IndexOf("\"panel_password_hash\"", StringComparison.Ordinal);
                if (idx < 0) return false;
                int colon = txt.IndexOf(':', idx);
                if (colon < 0) return false;
                string tail = txt.Substring(colon + 1).TrimStart();
                if (!tail.StartsWith("\"", StringComparison.Ordinal)) return false;
                int endQuote = tail.IndexOf('"', 1);
                return endQuote > 10; // non-empty PBKDF2 hex digest
            }
            catch
            {
                return false;
            }
        }

        public static bool ValidatePanelPassword(string password, out string error)
        {
            error = "";
            string pw = password ?? "";
            if (pw.Length < 12)
            {
                error = "面板登录密码至少需要 12 位字符。";
                return false;
            }
            if (pw.Trim().Equals("admin", StringComparison.OrdinalIgnoreCase))
            {
                error = "面板登录密码不能使用默认的 admin。";
                return false;
            }
            foreach (char ch in pw)
            {
                if (char.IsControl(ch))
                {
                    error = "面板登录密码不能包含控制字符或换行符。";
                    return false;
                }
            }
            return true;
        }

        public static bool IsExistingInstall(string installDir)
        {
            if (string.IsNullOrWhiteSpace(installDir)) return false;
            return File.Exists(Path.Combine(installDir, "qoder2api.exe"))
                || File.Exists(Path.Combine(installDir, "QoderManager.exe"))
                || File.Exists(Path.Combine(installDir, "qoder_proxy.py"));
        }

        public static bool ValidateInstallDir(string rawDir, out string error)
        {
            error = "";
            if (string.IsNullOrWhiteSpace(rawDir))
            {
                error = "安装目录不能为空。";
                return false;
            }
            string full;
            try
            {
                full = Path.GetFullPath(rawDir.Trim()).TrimEnd('\\', '/');
            }
            catch (Exception ex)
            {
                error = "安装目录路径无效：" + ex.Message;
                return false;
            }
            if (string.IsNullOrEmpty(full))
            {
                error = "安装目录路径无效。";
                return false;
            }
            string root = (Path.GetPathRoot(full) ?? "").TrimEnd('\\', '/');
            if (string.Equals(full, root, StringComparison.OrdinalIgnoreCase))
            {
                error = "不能直接安装到磁盘根目录（" + full + "\\），请选择专用子目录（例如 " + Path.Combine(full + "\\", "qoder2api") + "）。";
                return false;
            }

            Environment.SpecialFolder[] blockedFolders = new[]
            {
                Environment.SpecialFolder.Windows,
                Environment.SpecialFolder.System,
                Environment.SpecialFolder.SystemX86,
                Environment.SpecialFolder.ProgramFiles,
                Environment.SpecialFolder.ProgramFilesX86,
                Environment.SpecialFolder.CommonProgramFiles,
                Environment.SpecialFolder.UserProfile,
                Environment.SpecialFolder.Desktop,
                Environment.SpecialFolder.DesktopDirectory,
                Environment.SpecialFolder.Personal,
                Environment.SpecialFolder.ApplicationData,
                Environment.SpecialFolder.LocalApplicationData,
                Environment.SpecialFolder.CommonApplicationData,
                Environment.SpecialFolder.StartMenu,
                Environment.SpecialFolder.Programs
            };
            foreach (Environment.SpecialFolder sf in blockedFolders)
            {
                try
                {
                    string sp = (Environment.GetFolderPath(sf) ?? "").TrimEnd('\\', '/');
                    if (!string.IsNullOrEmpty(sp) && string.Equals(full, sp, StringComparison.OrdinalIgnoreCase))
                    {
                        error = "不能直接安装到系统或用户根目录（" + full + "），请选择专用子目录（例如 " + Path.Combine(full, "qoder2api") + "）。";
                        return false;
                    }
                }
                catch { }
            }
            try
            {
                string tmpRoot = Path.GetFullPath(Path.GetTempPath()).TrimEnd('\\', '/');
                if (string.Equals(full, tmpRoot, StringComparison.OrdinalIgnoreCase))
                {
                    error = "不能直接安装到系统临时目录根目录，请选择专用子目录。";
                    return false;
                }
            }
            catch { }

            if (Directory.Exists(full) && !IsExistingInstall(full))
            {
                try
                {
                    using (IEnumerator<string> en = Directory.EnumerateFileSystemEntries(full).GetEnumerator())
                    {
                        if (en.MoveNext())
                        {
                            error = "目标目录已包含其他文件且不是现有的 qoder2api 安装目录。为避免覆盖或卸载误删其他文件，请选择空目录或专用子目录（例如 " + Path.Combine(full, "qoder2api") + "）。";
                            return false;
                        }
                    }
                }
                catch (Exception ex)
                {
                    error = "无法检查目标目录内容：" + ex.Message;
                    return false;
                }
            }
            return true;
        }

        public static string GenerateStrongPassword(int length)
        {
            const string alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%&*-_";
            if (length < 16) length = 16;
            byte[] buf = new byte[length * 2];
            char[] chars = new char[length];
            using (RNGCryptoServiceProvider rng = new RNGCryptoServiceProvider())
            {
                rng.GetBytes(buf);
            }
            for (int i = 0; i < length; i++)
            {
                int val = ((buf[i * 2] << 8) | buf[i * 2 + 1]) % alphabet.Length;
                chars[i] = alphabet[val];
            }
            return new string(chars);
        }

        public static bool SelfTest(out string report)
        {
            StringBuilder sb = new StringBuilder();
            sb.AppendLine("qoder2apiSetup Self-Test (v" + AppVersion + "):");
            try
            {
                using (Stream res = Assembly.GetExecutingAssembly().GetManifestResourceStream(PayloadResourceName))
                {
                    if (res == null)
                    {
                        sb.AppendLine("  Payload : MISSING (" + PayloadResourceName + ")");
                        report = sb.ToString();
                        return false;
                    }
                    sb.AppendLine(string.Format("  Payload : {0:N2} MB", res.Length / (1024.0 * 1024.0)));
                    using (ZipArchive zip = new ZipArchive(res, ZipArchiveMode.Read, true))
                    {
                        HashSet<string> entries = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        string pthContent = "";
                        foreach (ZipArchiveEntry entry in zip.Entries)
                        {
                            string norm = entry.FullName.Replace('\\', '/');
                            entries.Add(norm);
                            if (norm.StartsWith("python/python", StringComparison.OrdinalIgnoreCase)
                                && norm.EndsWith("._pth", StringComparison.OrdinalIgnoreCase))
                            {
                                using (StreamReader sr = new StreamReader(entry.Open(), Encoding.UTF8))
                                {
                                    pthContent = sr.ReadToEnd();
                                }
                            }
                        }

                        string[] required = new[]
                        {
                            "qoder2api.exe",
                            "qoder_proxy.py",
                            "qoder_accounts.py",
                            "qoder_settings.py",
                            "qoder_wb_compat.py",
                            "web/out/index.html",
                            "python/python.exe",
                            "desktop-runtime/WebView2Loader.dll",
                            "desktop-runtime/Microsoft.Web.WebView2.Core.dll",
                            "desktop-runtime/Microsoft.Web.WebView2.WinForms.dll"
                        };

                        bool ok = true;
                        sb.AppendLine("  Entries : " + zip.Entries.Count);
                        foreach (string req in required)
                        {
                            bool has = entries.Contains(req);
                            sb.AppendLine("  Check   : " + req + " -> " + (has ? "OK" : "MISSING"));
                            if (!has) ok = false;
                        }
                        bool pthOk = pthContent.IndexOf("..", StringComparison.Ordinal) >= 0;
                        sb.AppendLine("  PthRoot : " + (pthOk ? "OK (contains '..')" : "MISSING '..' in ._pth"));
                        if (!pthOk) ok = false;

                        report = sb.ToString();
                        return ok;
                    }
                }
            }
            catch (Exception ex)
            {
                sb.AppendLine("  Error   : " + ex.Message);
                report = sb.ToString();
                return false;
            }
        }

        private static bool ContainsPathWithBoundary(string text, string targetPath)
        {
            if (string.IsNullOrEmpty(text) || string.IsNullOrEmpty(targetPath)) return false;
            string needle = targetPath.TrimEnd('\\', '/');
            int pos = 0;
            while (pos < text.Length)
            {
                int idx = text.IndexOf(needle, pos, StringComparison.OrdinalIgnoreCase);
                if (idx < 0) return false;
                bool leftOk = (idx == 0) || text[idx - 1] == '"' || text[idx - 1] == '\'' || char.IsWhiteSpace(text[idx - 1]) || text[idx - 1] == '=';
                int after = idx + needle.Length;
                bool rightOk = (after >= text.Length) || text[after] == '\\' || text[after] == '/' || text[after] == '"' || text[after] == '\'' || char.IsWhiteSpace(text[after]);
                if (leftOk && rightOk) return true;
                pos = idx + 1;
            }
            return false;
        }

        private static void StopTargetProcesses(string installDir, Action<string> log)
        {
            string fullDir = Path.GetFullPath(installDir).TrimEnd('\\', '/');
            if (!Directory.Exists(fullDir)) return;
            string dirPrefix = fullDir + "\\";

            int myPid = Process.GetCurrentProcess().Id;
            List<int> pids = new List<int>();
            try
            {
                using (ManagementObjectSearcher searcher = new ManagementObjectSearcher(
                    "SELECT ProcessId, Name, ExecutablePath, CommandLine FROM Win32_Process " +
                    "WHERE Name = 'qoder2api.exe' OR Name = 'QoderManager.exe' OR Name = 'msedgewebview2.exe' OR Name = 'python.exe' OR Name = 'pythonw.exe'"))
                {
                    foreach (ManagementObject obj in searcher.Get())
                    {
                        try
                        {
                            int pid = Convert.ToInt32(obj["ProcessId"]);
                            if (pid == myPid) continue;
                            string name = (Convert.ToString(obj["Name"]) ?? "").ToLowerInvariant();
                            string exe = Convert.ToString(obj["ExecutablePath"]) ?? "";
                            string cmd = Convert.ToString(obj["CommandLine"]) ?? "";
                            bool match = false;
                            if (name == "qoder2api.exe" || name == "qodermanager.exe")
                            {
                                match = exe.StartsWith(dirPrefix, StringComparison.OrdinalIgnoreCase);
                            }
                            else if (name == "msedgewebview2.exe")
                            {
                                match = ContainsPathWithBoundary(cmd, fullDir);
                            }
                            else if (name == "python.exe" || name == "pythonw.exe")
                            {
                                // Only target bundled python inside installDir, or a python process running this install's qoder_proxy.py.
                                match = exe.StartsWith(dirPrefix, StringComparison.OrdinalIgnoreCase)
                                    || (cmd.IndexOf("qoder_proxy.py", StringComparison.OrdinalIgnoreCase) >= 0
                                        && ContainsPathWithBoundary(cmd, fullDir));
                            }
                            if (match)
                            {
                                pids.Add(pid);
                            }
                        }
                        catch { }
                    }
                }
            }
            catch { }

            if (pids.Count == 0) return;
            log("正在停止目标目录中运行的 qoder2api 相关进程 (" + pids.Count + " 个)…");
            foreach (int pid in pids)
            {
                try
                {
                    using (Process p = Process.GetProcessById(pid))
                    {
                        if (!p.HasExited)
                        {
                            p.Kill();
                            p.WaitForExit(3000);
                        }
                    }
                }
                catch { }
            }
            Thread.Sleep(300);
        }

        private static bool IsUnderUserProfile(string path)
        {
            try
            {
                string full = Path.GetFullPath(path).TrimEnd('\\') + "\\";
                string[] safeRoots = new[]
                {
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                    Environment.GetFolderPath(Environment.SpecialFolder.UserProfile)
                };
                foreach (string root in safeRoots)
                {
                    if (string.IsNullOrEmpty(root)) continue;
                    string normRoot = Path.GetFullPath(root).TrimEnd('\\') + "\\";
                    if (full.StartsWith(normRoot, StringComparison.OrdinalIgnoreCase))
                        return true;
                }
            }
            catch { }
            return false;
        }

        private static void RestrictDirectoryAclToCurrentUser(string path, Action<string> onLog)
        {
            if (string.IsNullOrEmpty(path) || !Directory.Exists(path) || IsReparsePoint(path)) return;
            try
            {
                var identity = WindowsIdentity.GetCurrent();
                if (identity == null || identity.User == null) return;
                var sec = new DirectorySecurity();
                sec.SetAccessRuleProtection(true, false);
                var inherit = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
                sec.AddAccessRule(new FileSystemAccessRule(
                    identity.User, FileSystemRights.FullControl, inherit, PropagationFlags.None, AccessControlType.Allow));
                sec.AddAccessRule(new FileSystemAccessRule(
                    new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
                    FileSystemRights.FullControl, inherit, PropagationFlags.None, AccessControlType.Allow));
                sec.AddAccessRule(new FileSystemAccessRule(
                    new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null),
                    FileSystemRights.FullControl, inherit, PropagationFlags.None, AccessControlType.Allow));
                Directory.SetAccessControl(path, sec);
            }
            catch (Exception ex)
            {
                if (onLog != null)
                {
                    onLog("跳过目录权限收紧（非 NTFS 或无权限）：" + path + " (" + ex.Message + ")");
                }
            }
        }

        private static bool IsReparsePoint(string path)
        {
            try
            {
                return (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0;
            }
            catch
            {
                return false;
            }
        }

        private static void ClearReadOnlyAttributes(string path)
        {
            try
            {
                if (IsReparsePoint(path)) return;
                var stack = new Stack<string>();
                stack.Push(path);
                while (stack.Count > 0)
                {
                    string cur = stack.Pop();
                    if (IsReparsePoint(cur)) continue;
                    try
                    {
                        foreach (string file in Directory.EnumerateFiles(cur))
                        {
                            try
                            {
                                FileAttributes attrs = File.GetAttributes(file);
                                if ((attrs & FileAttributes.ReparsePoint) != 0) continue;
                                if ((attrs & FileAttributes.ReadOnly) != 0)
                                {
                                    File.SetAttributes(file, attrs & ~FileAttributes.ReadOnly);
                                }
                            }
                            catch { }
                        }
                        foreach (string sub in Directory.EnumerateDirectories(cur))
                        {
                            if (!IsReparsePoint(sub)) stack.Push(sub);
                        }
                    }
                    catch { }
                }
            }
            catch { }
        }

        private static void SafeDeleteDir(string path)
        {
            if (!Directory.Exists(path)) return;
            if (IsReparsePoint(path))
            {
                // Never recurse into a junction/symlink target; unlink the reparse point itself only.
                try { Directory.Delete(path, false); } catch { }
                return;
            }
            Exception lastEx = null;
            int[] waits = new[] { 250, 400, 600, 800, 1000 };
            for (int attempt = 0; attempt < waits.Length; attempt++)
            {
                try
                {
                    ClearReadOnlyAttributes(path);
                    Directory.Delete(path, true);
                    return;
                }
                catch (Exception ex)
                {
                    lastEx = ex;
                    if (!Directory.Exists(path)) return;
                    Thread.Sleep(waits[attempt]);
                }
            }
            if (Directory.Exists(path))
            {
                throw new IOException("无法清理目录（文件可能被占用）：" + path + (lastEx != null ? (" — " + lastEx.Message) : ""), lastEx);
            }
        }

        private static void MoveDirectoryWithRetry(string src, string dst)
        {
            string parent = Path.GetDirectoryName(dst);
            if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
            Exception lastEx = null;
            int[] waits = new[] { 250, 400, 600, 800, 1000 };
            for (int attempt = 0; attempt < waits.Length; attempt++)
            {
                try
                {
                    Directory.Move(src, dst);
                    return;
                }
                catch (Exception ex)
                {
                    lastEx = ex;
                    Thread.Sleep(waits[attempt]);
                }
            }
            throw new IOException("无法切换目录 " + src + " -> " + dst + (lastEx != null ? (" — " + lastEx.Message) : ""), lastEx);
        }

        private static void CreateShortcut(string shortcutPath, string targetPath, string workingDir, string description)
        {
            string dir = Path.GetDirectoryName(shortcutPath);
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) return;
            object shell = Activator.CreateInstance(shellType);
            try
            {
                object sc = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { shortcutPath });
                Type scType = sc.GetType();
                scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, sc, new object[] { targetPath });
                scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, sc, new object[] { workingDir });
                scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, sc, new object[] { targetPath + ",0" });
                scType.InvokeMember("Description", BindingFlags.SetProperty, null, sc, new object[] { description });
                scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, sc, null);
                try { Marshal.FinalReleaseComObject(sc); } catch { }
            }
            finally
            {
                try { Marshal.FinalReleaseComObject(shell); } catch { }
            }
        }

        private static List<string> ReadPriorLooseManifestEntries(string installDir)
        {
            List<string> prevEntries = new List<string>();
            string manifestPath = Path.Combine(installDir, "install-manifest.txt");
            if (!File.Exists(manifestPath)) return prevEntries;
            try
            {
                foreach (string rawLine in File.ReadAllLines(manifestPath, Encoding.UTF8))
                {
                    string prev = (rawLine ?? "").Trim().Replace('\\', '/').TrimStart('/');
                    if (string.IsNullOrEmpty(prev)) continue;
                    if (IsRuntimeSubdirPath(prev)
                        || prev.StartsWith("accounts/", StringComparison.OrdinalIgnoreCase)
                        || prev.StartsWith("logs/", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(prev, "uninstall.ps1", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(prev, "Uninstall.cmd", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(prev, "install-manifest.txt", StringComparison.OrdinalIgnoreCase))
                        continue;
                    prevEntries.Add(prev);
                }
            }
            catch { }
            return prevEntries;
        }

        private static void WriteInstallManifest(string installDir, ICollection<string> relFiles)
        {
            string manifestPath = Path.Combine(installDir, "install-manifest.txt");
            HashSet<string> entries = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            if (relFiles != null)
            {
                foreach (string rel in relFiles)
                {
                    string norm = (rel ?? "").Trim().Replace('/', '\\').TrimStart('\\');
                    if (string.IsNullOrEmpty(norm)) continue;
                    if (norm.StartsWith("accounts\\", StringComparison.OrdinalIgnoreCase)
                        || norm.StartsWith("logs\\", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(norm, "uninstall.ps1", StringComparison.OrdinalIgnoreCase))
                        continue;
                    entries.Add(norm);
                }
            }
            entries.Add("Uninstall.cmd");
            entries.Add("install-manifest.txt");

            List<string> sorted = new List<string>(entries);
            sorted.Sort(StringComparer.OrdinalIgnoreCase);
            File.WriteAllLines(manifestPath, sorted.ToArray(), new UTF8Encoding(false));
        }

        private static void WriteUninstallerAndRegistry(string installDir, long estimatedKb, ICollection<string> installedFiles, bool registerUninstall)
        {
            WriteInstallManifest(installDir, installedFiles);
            string uninstallPs1 = Path.Combine(installDir, "uninstall.ps1");
            string uninstallCmd = Path.Combine(installDir, "Uninstall.cmd");

            string psScript = @"# qoder2api Uninstaller
param([switch]$Silent, [switch]$RemoveData)
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms

$InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$KeepData = -not $RemoveData

if (-not $Silent) {
    $ans = [System.Windows.Forms.MessageBox]::Show(
        ""确定要卸载 qoder2api 吗？`r`n`r`n安装目录: $InstallDir"",
        '卸载 qoder2api',
        [System.Windows.Forms.MessageBoxButtons]::YesNo,
        [System.Windows.Forms.MessageBoxIcon]::Question
    )
    if ($ans -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }

    $dataAns = [System.Windows.Forms.MessageBox]::Show(
        ""是否保留本地账号配置与使用日志（accounts / logs 目录）？`r`n`r`n选择「是」：仅移除程序文件，保留账号与配置（推荐）`r`n选择「否」：彻底删除全部数据"",
        '保留用户数据',
        [System.Windows.Forms.MessageBoxButtons]::YesNo,
        [System.Windows.Forms.MessageBoxIcon]::Question
    )
    $KeepData = ($dataAns -eq [System.Windows.Forms.DialogResult]::Yes)
}

# Stop running processes strictly inside this install directory (with path boundary check)
$norm = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\','/')
$normPrefix = $norm + '\'

function Test-PathBoundaryMatch([string]$text, [string]$needle) {
    if ([string]::IsNullOrEmpty($text) -or [string]::IsNullOrEmpty($needle)) { return $false }
    $pos = 0
    while ($pos -lt $text.Length) {
        $idx = $text.IndexOf($needle, $pos, [System.StringComparison]::OrdinalIgnoreCase)
        if ($idx -lt 0) { return $false }
        $leftOk = ($idx -eq 0) -or ($text[$idx - 1] -in @('""', '''', '=', ' ', ""`t""))
        $after = $idx + $needle.Length
        $rightOk = ($after -ge $text.Length) -or ($text[$after] -in @('\', '/', '""', '''', ' ', ""`t""))
        if ($leftOk -and $rightOk) { return $true }
        $pos = $idx + 1
    }
    return $false
}

Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -in @('qoder2api.exe','QoderManager.exe') -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($normPrefix, [System.StringComparison]::OrdinalIgnoreCase)) -or
    ($_.Name -ieq 'msedgewebview2.exe' -and (Test-PathBoundaryMatch $_.CommandLine $norm)) -or
    ($_.Name -in @('python.exe','pythonw.exe') -and (
        ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($normPrefix, [System.StringComparison]::OrdinalIgnoreCase)) -or
        (($_.CommandLine -match 'qoder_proxy\.py') -and (Test-PathBoundaryMatch $_.CommandLine $norm))
    ))
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 600

# Remove shortcuts & startup key
$desktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'qoder2api.lnk'
$startMenuLnk = Join-Path ([Environment]::GetFolderPath('Programs')) 'qoder2api.lnk'
if (Test-Path -LiteralPath $desktopLnk) { Remove-Item -LiteralPath $desktopLnk -Force }
if (Test-Path -LiteralPath $startMenuLnk) { Remove-Item -LiteralPath $startMenuLnk -Force }
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'qoder2api' -ErrorAction SilentlyContinue

# Remove only files owned by qoder2api BEFORE unregistering Uninstall entry
# so that a blocked/partial uninstall remains recoverable from Windows Settings -> Apps.
$hadDeleteError = $false
$manifestPath = Join-Path $norm 'install-manifest.txt'
$trackedDirs = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
    Get-Content -LiteralPath $manifestPath -Encoding UTF8 | ForEach-Object {
        $rel = ($_ -as [string]).Trim()
        if ([string]::IsNullOrEmpty($rel) -or $rel -ieq 'uninstall.ps1') { return }
        if ($rel.StartsWith('accounts\', [System.StringComparison]::OrdinalIgnoreCase) -or
            $rel.StartsWith('logs\', [System.StringComparison]::OrdinalIgnoreCase)) { return }
        $full = [System.IO.Path]::GetFullPath((Join-Path $norm $rel))
        if (-not $full.StartsWith($normPrefix, [System.StringComparison]::OrdinalIgnoreCase)) { return }
        if (Test-Path -LiteralPath $full -PathType Leaf) {
            try { Remove-Item -LiteralPath $full -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
        }
        $p = [System.IO.Path]::GetDirectoryName($full)
        while ($p -and $p.StartsWith($normPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            [void]$trackedDirs.Add($p)
            $p = [System.IO.Path]::GetDirectoryName($p)
        }
    }
    if (-not $hadDeleteError -and (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        Remove-Item -LiteralPath $manifestPath -Force
    }
} else {
    foreach ($d in @('python','desktop-runtime','web')) {
        $dp = Join-Path $norm $d
        if (Test-Path -LiteralPath $dp -PathType Container) {
            try { Remove-Item -LiteralPath $dp -Recurse -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
        }
    }
    foreach ($f in @('qoder2api.exe','QoderManager.exe','Uninstall.cmd','baseprompt.json','qoder_catalog_cn.json','qoder_catalog_intl.json','start-qoder-proxy.bat','stop-qoder-proxy.bat','allow-firewall.bat','README.md','WEBUI.md','CHANGELOG.md','LICENSE','THIRD_PARTY_NOTICES.md')) {
        $fp = Join-Path $norm $f
        if (Test-Path -LiteralPath $fp -PathType Leaf) {
            try { Remove-Item -LiteralPath $fp -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
        }
    }
    Get-ChildItem -LiteralPath $norm -Filter 'qoder_*.py' -File | ForEach-Object {
        try { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
    }
    Get-ChildItem -LiteralPath $norm -Filter '_*.py' -File | ForEach-Object {
        try { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
    }
}

$pycacheDir = Join-Path $norm '__pycache__'
if (Test-Path -LiteralPath $pycacheDir -PathType Container) {
    Remove-Item -LiteralPath $pycacheDir -Recurse -Force
}
$pidFile = Join-Path $norm 'qoder-proxy.pid'
if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
    Remove-Item -LiteralPath $pidFile -Force
}

if (-not $KeepData) {
    foreach ($dataDir in @('accounts','logs','usage','backups','umid','desktop-data')) {
        $dp = Join-Path $norm $dataDir
        if (Test-Path -LiteralPath $dp -PathType Container) {
            try { Remove-Item -LiteralPath $dp -Recurse -Force -ErrorAction Stop } catch { $hadDeleteError = $true }
        }
    }
}

# Remove emptied program subdirectories bottom-up
$trackedDirs | Sort-Object Length -Descending | ForEach-Object {
    if ((Test-Path -LiteralPath $_ -PathType Container) -and -not (Get-ChildItem -LiteralPath $_ -Force | Select-Object -First 1)) {
        Remove-Item -LiteralPath $_ -Force
    }
}

# Remove Uninstall registry entry only after core program files are gone
$coreExeStillPresent = Test-Path -LiteralPath (Join-Path $norm 'qoder2api.exe') -PathType Leaf
if (-not $coreExeStillPresent -and -not $hadDeleteError) {
    Remove-Item -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\qoder2api' -Recurse -Force -ErrorAction SilentlyContinue
}

# Self-delete uninstall.ps1 and remove $InstallDir ONLY if completely empty
$escapedDir = $norm.Replace('''', '''''')
$escapedPs1 = (Join-Path $norm 'uninstall.ps1').Replace('''', '''''')
if (-not $coreExeStillPresent -and -not $hadDeleteError) {
    $cleanupCmd = ""Start-Sleep -Seconds 2; Remove-Item -LiteralPath '$escapedPs1' -Force -ErrorAction SilentlyContinue; if ((Test-Path -LiteralPath '$escapedDir' -PathType Container) -and -not (Get-ChildItem -LiteralPath '$escapedDir' -Force | Select-Object -First 1)) { Remove-Item -LiteralPath '$escapedDir' -Force -ErrorAction SilentlyContinue }""
    Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile', '-WindowStyle', 'Hidden', '-Command', $cleanupCmd -WindowStyle Hidden
}

if (-not $Silent) {
    if ($coreExeStillPresent -or $hadDeleteError) {
        [System.Windows.Forms.MessageBox]::Show(
            ""部分程序文件因被占用未能删除，已保留卸载入口。请关闭相关程序后在「设置 → 应用」中重试卸载。"",
            '卸载未完全完成',
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Warning
        ) | Out-Null
    } else {
        $tail = if ($KeepData) { ""`r`n已保留账号与日志目录：$InstallDir\accounts"" } else { '' }
        [System.Windows.Forms.MessageBox]::Show(
            ""qoder2api 已卸载完成。$tail"",
            '卸载完成',
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Information
        ) | Out-Null
    }
}
";
            File.WriteAllText(uninstallPs1, psScript, new UTF8Encoding(true));
            File.WriteAllText(uninstallCmd,
                "@echo off\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"%~dp0uninstall.ps1\" %*\r\n",
                Encoding.ASCII);

            if (!registerUninstall) return;

            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallRegPath))
                {
                    if (key != null)
                    {
                        string exePath = Path.Combine(installDir, "qoder2api.exe");
                        key.SetValue("DisplayName", "qoder2api");
                        key.SetValue("DisplayVersion", AppVersion);
                        key.SetValue("Publisher", "qoder2api");
                        key.SetValue("InstallLocation", installDir);
                        key.SetValue("DisplayIcon", exePath + ",0");
                        key.SetValue("UninstallString",
                            "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + uninstallPs1 + "\"");
                        key.SetValue("QuietUninstallString",
                            "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + uninstallPs1 + "\" -Silent");
                        key.SetValue("URLInfoAbout", "https://github.com/winter-maple/qoder2api");
                        key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                        key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                        key.SetValue("EstimatedSize", (int)Math.Max(1, estimatedKb), RegistryValueKind.DWord);
                    }
                }
            }
            catch { }
        }

        private static void ProvisionPanelPassword(string installDir, string password, Action<string> log)
        {
            if (string.IsNullOrEmpty(password)) return;
            string pyExe = Path.Combine(installDir, "python", "python.exe");
            string accDir = Path.Combine(installDir, "accounts");
            if (!File.Exists(pyExe))
            {
                throw new InvalidOperationException("找不到内嵌 Python 运行时：" + pyExe);
            }
            Directory.CreateDirectory(accDir);

            log("正在写入初始化面板密码（PBKDF2-SHA256 哈希，明文不落盘）…");
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = pyExe;
            psi.Arguments = "-c \"import sys, qoder_settings; pw = sys.stdin.read().rstrip('\\r\\n'); qoder_settings.set_panel_password(sys.argv[1], pw)\" \"" + accDir + "\"";
            psi.WorkingDirectory = installDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardInput = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";

            using (Process p = Process.Start(psi))
            {
                if (p == null) throw new InvalidOperationException("无法启动内嵌 Python 进程");
                using (StreamWriter sw = new StreamWriter(p.StandardInput.BaseStream, new UTF8Encoding(false)))
                {
                    sw.Write(password);
                    sw.Flush();
                }
                string stderr = p.StandardError.ReadToEnd();
                if (!p.WaitForExit(15000))
                {
                    try { p.Kill(); } catch { }
                    throw new TimeoutException("设置面板密码超时");
                }
                if (p.ExitCode != 0)
                {
                    throw new InvalidOperationException("设置面板密码失败：" + (string.IsNullOrWhiteSpace(stderr) ? ("exit " + p.ExitCode) : stderr.Trim()));
                }
            }
        }

        private static void CopyFileWithRetry(string src, string dst)
        {
            Exception lastEx = null;
            int[] waits = new[] { 200, 350, 550, 800, 1000 };
            for (int attempt = 0; attempt <= waits.Length; attempt++)
            {
                try
                {
                    File.Copy(src, dst, true);
                    return;
                }
                catch (Exception ex)
                {
                    lastEx = ex;
                    if (attempt < waits.Length) Thread.Sleep(waits[attempt]);
                }
            }
            if (lastEx != null) throw lastEx;
        }

        private static void WaitForParentExit(int waitPid, Action<string> onLog)
        {
            if (waitPid <= 0) return;
            int myPid = Process.GetCurrentProcess().Id;
            if (waitPid == myPid) return;
            try
            {
                using (Process p = Process.GetProcessById(waitPid))
                {
                    if (!p.HasExited)
                    {
                        onLog("等待旧版进程优雅退出（PID " + waitPid + "）…");
                        p.WaitForExit(3500);
                    }
                }
            }
            catch { }
        }

        public static string SanitizeLaunchArgs(string raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return "";
            string[] tokens = raw.Split(new[] { ' ', '\t', '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
            List<string> safe = new List<string>();
            for (int i = 0; i < tokens.Length; i++)
            {
                string t = tokens[i].Trim();
                string low = t.ToLowerInvariant();
                if (low == "--tray" || low == "--silent" || low == "--devtools" || low == "--debug")
                {
                    safe.Add(low);
                }
                else if (low == "--port" && i + 1 < tokens.Length)
                {
                    int p;
                    if (int.TryParse(tokens[i + 1], out p) && p >= 1024 && p <= 65535)
                    {
                        safe.Add("--port");
                        safe.Add(p.ToString());
                    }
                    i++;
                }
            }
            return string.Join(" ", safe.ToArray());
        }

        private static string EscapeJson(string s)
        {
            if (string.IsNullOrEmpty(s)) return "";
            StringBuilder sb = new StringBuilder(s.Length + 8);
            foreach (char ch in s)
            {
                if (ch == '\\') sb.Append("\\\\");
                else if (ch == '"') sb.Append("\\\"");
                else if (ch == '\r') sb.Append("\\r");
                else if (ch == '\n') sb.Append("\\n");
                else if (ch == '\t') sb.Append("\\t");
                else if (ch < 32) sb.AppendFormat("\\u{0:x4}", (int)ch);
                else sb.Append(ch);
            }
            return sb.ToString();
        }

        public static void WriteSilentStatus(string statusFile, bool ok, string installDir, string error, bool rolledBack, List<string> logs)
        {
            if (string.IsNullOrWhiteSpace(statusFile)) return;
            try
            {
                string full = Path.GetFullPath(statusFile.Trim());
                string parent = Path.GetDirectoryName(full);
                if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                StringBuilder sb = new StringBuilder();
                sb.Append("{");
                sb.Append("\"ok\":").Append(ok ? "true" : "false").Append(",");
                sb.Append("\"running\":false,");
                sb.Append("\"step\":\"").Append(ok ? "done" : "failed").Append("\",");
                sb.Append("\"version\":\"").Append(EscapeJson(AppVersion)).Append("\",");
                sb.Append("\"target_dir\":\"").Append(EscapeJson(installDir ?? "")).Append("\",");
                sb.Append("\"finished_at\":").Append((long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds).Append(",");
                sb.Append("\"rolled_back\":").Append(rolledBack ? "true" : "false").Append(",");
                sb.Append("\"error\":\"").Append(EscapeJson(error ?? "")).Append("\",");
                sb.Append("\"logs\":[");
                if (logs != null)
                {
                    int start = Math.Max(0, logs.Count - 40);
                    for (int i = start; i < logs.Count; i++)
                    {
                        if (i > start) sb.Append(",");
                        sb.Append("\"").Append(EscapeJson(logs[i])).Append("\"");
                    }
                }
                sb.Append("]}");
                string tmp = full + "." + Process.GetCurrentProcess().Id + ".tmp";
                File.WriteAllText(tmp, sb.ToString(), new UTF8Encoding(false));
                for (int attempt = 0; attempt < 5; attempt++)
                {
                    try
                    {
                        if (File.Exists(full))
                        {
                            File.Replace(tmp, full, null, true);
                        }
                        else
                        {
                            File.Move(tmp, full);
                        }
                        break;
                    }
                    catch (IOException)
                    {
                        if (attempt == 4)
                        {
                            try { File.Copy(tmp, full, true); } catch { }
                            try { if (File.Exists(tmp)) File.Delete(tmp); } catch { }
                        }
                        else
                        {
                            Thread.Sleep(60);
                        }
                    }
                }
            }
            catch { }
        }

        private static bool IsRuntimeSubdirPath(string normRel)
        {
            return normRel.StartsWith("web/out/", StringComparison.OrdinalIgnoreCase)
                || normRel.StartsWith("desktop-runtime/", StringComparison.OrdinalIgnoreCase)
                || normRel.StartsWith("python/", StringComparison.OrdinalIgnoreCase);
        }

        public static void RunInstall(InstallOptions opts, Action<int, string> onProgress, Action<string> onLog)
        {
            // 1. Pre-validate directory and password BEFORE stopping any process or modifying existing files.
            string dirError;
            if (!ValidateInstallDir(opts.InstallDir, out dirError))
                throw new ArgumentException(dirError);
            string dir = Path.GetFullPath((opts.InstallDir ?? "").Trim()).TrimEnd('\\', '/');

            bool hasExistingPassword = HasExistingPanelPassword(dir);
            if (!hasExistingPassword && !string.IsNullOrEmpty(opts.PanelPassword))
            {
                string pwError;
                if (!ValidatePanelPassword(opts.PanelPassword, out pwError))
                    throw new ArgumentException(pwError);
            }

            bool isUpgrade = IsExistingInstall(dir);
            onProgress(5, isUpgrade ? "准备升级已有安装…" : "准备安装目录…");
            onLog("目标目录：" + dir + (isUpgrade ? "（事务化升级模式，保留 accounts 与 logs）" : "（全新安装）"));

            string parentDir = Path.GetDirectoryName(dir);
            if (string.IsNullOrEmpty(parentDir))
                throw new ArgumentException("安装目录缺少父目录：" + dir);
            Directory.CreateDirectory(parentDir);

            string txId = Guid.NewGuid().ToString("N").Substring(0, 8);
            string stagingDir = Path.Combine(parentDir, ".qm-staging-" + txId);
            string rollbackDir = Path.Combine(parentDir, ".qm-rollback-" + txId);

            long totalExtractedBytes = 0;
            HashSet<string> installedFiles = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            List<string> stagedLooseFiles = new List<string>();
            List<string> swappedRuntimeDirs = new List<string>();
            Dictionary<string, string> backedUpFiles = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            List<string> newlyAddedFiles = new List<string>();
            bool targetCreatedFresh = !Directory.Exists(dir);
            bool stoppedProcesses = false;
            bool committed = false;

            try
            {
                // 2. Extract complete payload into sibling staging directory first (existing install stays untouched).
                onProgress(12, "正在解压程序载荷至临时暂存区…");
                Directory.CreateDirectory(stagingDir);
                string rootWithSep = stagingDir.EndsWith(Path.DirectorySeparatorChar.ToString(), StringComparison.Ordinal)
                    ? stagingDir
                    : (stagingDir + Path.DirectorySeparatorChar);

                using (Stream res = Assembly.GetExecutingAssembly().GetManifestResourceStream(PayloadResourceName))
                {
                    if (res == null)
                        throw new InvalidOperationException("安装包内部缺少程序载荷 (" + PayloadResourceName + ")");

                    using (ZipArchive zip = new ZipArchive(res, ZipArchiveMode.Read, true))
                    {
                        int total = Math.Max(1, zip.Entries.Count);
                        int idx = 0;
                        foreach (ZipArchiveEntry entry in zip.Entries)
                        {
                            idx++;
                            string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                            if (string.IsNullOrEmpty(rel)) continue;

                            string dest = Path.GetFullPath(Path.Combine(rootWithSep, rel));
                            if (!dest.StartsWith(rootWithSep, StringComparison.OrdinalIgnoreCase))
                            {
                                throw new InvalidOperationException("检测到非法压缩路径，已拦截：" + entry.FullName);
                            }

                            if (entry.FullName.EndsWith("/", StringComparison.Ordinal) || entry.FullName.EndsWith("\\", StringComparison.Ordinal))
                            {
                                Directory.CreateDirectory(dest);
                                continue;
                            }

                            string normRel = entry.FullName.Replace('\\', '/');
                            string parent = Path.GetDirectoryName(dest);
                            if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);

                            using (Stream src = entry.Open())
                            using (FileStream dst = new FileStream(dest, FileMode.Create, FileAccess.Write, FileShare.None))
                            {
                                src.CopyTo(dst);
                            }
                            if (!normRel.StartsWith("accounts/", StringComparison.OrdinalIgnoreCase)
                                && !normRel.StartsWith("logs/", StringComparison.OrdinalIgnoreCase))
                            {
                                installedFiles.Add(rel.TrimStart(Path.DirectorySeparatorChar));
                            }
                            if (!IsRuntimeSubdirPath(normRel))
                            {
                                stagedLooseFiles.Add(normRel);
                            }
                            totalExtractedBytes += entry.Length;

                            if (idx == total || idx % 15 == 0)
                            {
                                int pct = 12 + (int)(idx * 50.0 / total);
                                onProgress(pct, string.Format("正在解压暂存文件 ({0}/{1})…", idx, total));
                            }
                        }
                    }
                }

                // 3. Verify critical files in staging BEFORE stopping processes or swapping existing installation.
                string[] criticalFiles = new[]
                {
                    "qoder2api.exe",
                    "qoder_proxy.py",
                    Path.Combine("web", "out", "index.html"),
                    Path.Combine("python", "python.exe"),
                    Path.Combine("desktop-runtime", "WebView2Loader.dll")
                };
                foreach (string cf in criticalFiles)
                {
                    if (!File.Exists(Path.Combine(stagingDir, cf)))
                    {
                        throw new InvalidOperationException("暂存区载荷校验失败，缺少关键文件：" + cf);
                    }
                }
                onLog(string.Format("暂存区解压与完整性校验完成（共 {0:N1} MB，内置 Python 3.12 运行时）。", totalExtractedBytes / (1024.0 * 1024.0)));

                // 4. Stop running processes strictly inside target dir, then atomically swap runtime dirs & files.
                onProgress(66, "正在停止旧版进程并切换程序文件…");
                WaitForParentExit(opts.WaitPid, onLog);
                stoppedProcesses = true;
                StopTargetProcesses(dir, onLog);
                Directory.CreateDirectory(dir);
                string accountsDir = Path.Combine(dir, "accounts");
                string logsDir = Path.Combine(dir, "logs");
                Directory.CreateDirectory(accountsDir);
                Directory.CreateDirectory(logsDir);
                if (!IsUnderUserProfile(dir))
                {
                    RestrictDirectoryAclToCurrentUser(dir, onLog);
                }
                RestrictDirectoryAclToCurrentUser(accountsDir, onLog);
                RestrictDirectoryAclToCurrentUser(logsDir, onLog);
                Directory.CreateDirectory(rollbackDir);

                string[] runtimeSubdirs = new[]
                {
                    Path.Combine("web", "out"),
                    "desktop-runtime",
                    "python"
                };
                foreach (string sub in runtimeSubdirs)
                {
                    string stagedSub = Path.Combine(stagingDir, sub);
                    string targetSub = Path.Combine(dir, sub);
                    string backupSub = Path.Combine(rollbackDir, sub);
                    if (!Directory.Exists(stagedSub)) continue;

                    if (Directory.Exists(targetSub))
                    {
                        MoveDirectoryWithRetry(targetSub, backupSub);
                    }
                    swappedRuntimeDirs.Add(sub);
                    MoveDirectoryWithRetry(stagedSub, targetSub);
                }

                onProgress(78, "正在更新核心程序与配置文件…");
                string targetWithSep = dir + Path.DirectorySeparatorChar;
                HashSet<string> newLooseSet = new HashSet<string>(stagedLooseFiles, StringComparer.OrdinalIgnoreCase);
                List<string> priorLooseEntries = ReadPriorLooseManifestEntries(dir);
                foreach (string normRel in stagedLooseFiles)
                {
                    string rel = normRel.Replace('/', Path.DirectorySeparatorChar).TrimStart(Path.DirectorySeparatorChar);
                    string srcFile = Path.Combine(stagingDir, rel);
                    string dstFile = Path.GetFullPath(Path.Combine(targetWithSep, rel));
                    if (!dstFile.StartsWith(targetWithSep, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidOperationException("目标文件路径越界：" + normRel);

                    // Preserve existing user data under accounts/ and logs/
                    if ((normRel.StartsWith("accounts/", StringComparison.OrdinalIgnoreCase)
                         || normRel.StartsWith("logs/", StringComparison.OrdinalIgnoreCase))
                        && File.Exists(dstFile))
                    {
                        continue;
                    }

                    string dstParent = Path.GetDirectoryName(dstFile);
                    if (!string.IsNullOrEmpty(dstParent)) Directory.CreateDirectory(dstParent);

                    if (File.Exists(dstFile))
                    {
                        string bakFile = Path.Combine(rollbackDir, rel);
                        string bakParent = Path.GetDirectoryName(bakFile);
                        if (!string.IsNullOrEmpty(bakParent)) Directory.CreateDirectory(bakParent);
                        File.Copy(dstFile, bakFile, true);
                        backedUpFiles[rel] = bakFile;
                    }
                    else
                    {
                        newlyAddedFiles.Add(rel);
                    }
                    CopyFileWithRetry(srcFile, dstFile);
                }

                // Remove obsolete loose files from prior install-manifest.txt (backed up for rollback)
                foreach (string oldNorm in priorLooseEntries)
                {
                    if (newLooseSet.Contains(oldNorm)) continue;
                    string rel = oldNorm.Replace('/', Path.DirectorySeparatorChar).TrimStart(Path.DirectorySeparatorChar);
                    string oldFile = Path.GetFullPath(Path.Combine(targetWithSep, rel));
                    if (!oldFile.StartsWith(targetWithSep, StringComparison.OrdinalIgnoreCase)) continue;
                    if (!File.Exists(oldFile)) continue;
                    try
                    {
                        if ((File.GetAttributes(oldFile) & FileAttributes.ReparsePoint) != 0) continue;
                    }
                    catch { continue; }
                    string bakFile = Path.Combine(rollbackDir, rel);
                    string bakParent = Path.GetDirectoryName(bakFile);
                    if (!string.IsNullOrEmpty(bakParent)) Directory.CreateDirectory(bakParent);
                    File.Copy(oldFile, bakFile, true);
                    backedUpFiles[rel] = bakFile;
                    try { File.Delete(oldFile); } catch { }
                }

                // Best-effort clear stale root __pycache__ so deleted .pyc files don't linger
                try
                {
                    string pycache = Path.Combine(dir, "__pycache__");
                    if (Directory.Exists(pycache) && !IsReparsePoint(pycache))
                        SafeDeleteDir(pycache);
                }
                catch { }

                // Clean up legacy QoderManager executable / shortcuts / uninstall key from pre-rename installs
                try
                {
                    string legacyExe = Path.Combine(dir, "QoderManager.exe");
                    if (File.Exists(legacyExe) && !IsReparsePoint(legacyExe))
                    {
                        File.Delete(legacyExe);
                        onLog("已清理旧版遗留文件：QoderManager.exe");
                    }
                    string[] legacyLinks = new[]
                    {
                        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Desktop), "Qoder Manager.lnk"),
                        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Desktop), "QoderManager.lnk"),
                        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "Qoder Manager.lnk"),
                        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "QoderManager.lnk"),
                    };
                    foreach (string lnk in legacyLinks)
                    {
                        if (File.Exists(lnk) && !IsReparsePoint(lnk))
                        {
                            try { File.Delete(lnk); } catch { }
                        }
                    }
                    if (opts.RegisterUninstall)
                    {
                        try
                        {
                            Registry.CurrentUser.DeleteSubKeyTree(
                                @"Software\Microsoft\Windows\CurrentVersion\Uninstall\QoderManager", false);
                        }
                        catch { }
                    }
                }
                catch { }

                if (!HasExistingPanelPassword(dir) && !string.IsNullOrEmpty(opts.PanelPassword))
                {
                    onProgress(84, "正在配置初始面板密码…");
                    ProvisionPanelPassword(dir, opts.PanelPassword, onLog);
                    onLog("面板密码已配置完成。");
                }

                committed = true;

                onProgress(90, "正在注册快捷方式与卸载信息…");
                string exePath = Path.Combine(dir, "qoder2api.exe");
                if (opts.CreateDesktopShortcut)
                {
                    string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Desktop), "qoder2api.lnk");
                    CreateShortcut(desktopLnk, exePath, dir, "qoder2api 桌面控制台");
                    onLog("已创建桌面快捷方式：" + desktopLnk);
                }
                if (opts.CreateStartMenuShortcut)
                {
                    string startLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "qoder2api.lnk");
                    CreateShortcut(startLnk, exePath, dir, "qoder2api 桌面控制台");
                    onLog("已创建开始菜单快捷方式：" + startLnk);
                }
                if (opts.CreateDesktopShortcut || opts.CreateStartMenuShortcut)
                {
                    Native.NotifyShellIconsChanged();
                }
                WriteUninstallerAndRegistry(dir, totalExtractedBytes / 1024, installedFiles, opts.RegisterUninstall);
                onLog(opts.RegisterUninstall
                    ? "已写入卸载入口（可在 Windows「设置 → 应用」中一键卸载）。"
                    : "已跳过系统卸载注册表写入（--no-register）。");

                onProgress(100, "安装完成！");
                // Write terminal silent status BEFORE launching the new process so the restarted
                // gateway reads step=done cleanly with zero sharing-violation race.
                if (!string.IsNullOrWhiteSpace(opts.StatusFile))
                {
                    WriteSilentStatus(opts.StatusFile, true, dir, "", false, opts.SilentLogs);
                    opts.StatusWritten = true;
                }
                if (opts.LaunchAfterInstall && File.Exists(exePath))
                {
                    onLog("正在启动 qoder2api…");
                    ProcessStartInfo launch = new ProcessStartInfo(exePath);
                    launch.WorkingDirectory = dir;
                    string safeArgs = SanitizeLaunchArgs(opts.LaunchArgs);
                    if (!string.IsNullOrEmpty(safeArgs)) launch.Arguments = safeArgs;
                    launch.UseShellExecute = true;
                    Process.Start(launch);
                }
            }
            catch (Exception ex)
            {
                if (!committed && (swappedRuntimeDirs.Count > 0 || backedUpFiles.Count > 0 || newlyAddedFiles.Count > 0))
                {
                    onLog("安装/升级中途出错，正在自动回滚至原有状态…");
                    try
                    {
                        foreach (string rel in newlyAddedFiles)
                        {
                            try
                            {
                                string p = Path.Combine(dir, rel);
                                if (File.Exists(p)) File.Delete(p);
                            }
                            catch { }
                        }
                        foreach (KeyValuePair<string, string> kv in backedUpFiles)
                        {
                            try
                            {
                                string dst = Path.Combine(dir, kv.Key);
                                if (File.Exists(kv.Value)) CopyFileWithRetry(kv.Value, dst);
                            }
                            catch { }
                        }
                        for (int i = swappedRuntimeDirs.Count - 1; i >= 0; i--)
                        {
                            string sub = swappedRuntimeDirs[i];
                            string targetSub = Path.Combine(dir, sub);
                            string backupSub = Path.Combine(rollbackDir, sub);
                            try
                            {
                                if (Directory.Exists(targetSub)) SafeDeleteDir(targetSub);
                                if (Directory.Exists(backupSub)) MoveDirectoryWithRetry(backupSub, targetSub);
                            }
                            catch { }
                        }
                        if (targetCreatedFresh && Directory.Exists(dir))
                        {
                            try { SafeDeleteDir(dir); } catch { }
                        }
                        opts.DidRollback = true;
                        onLog("已回滚原有安装文件。");
                    }
                    catch { }
                }
                if (!string.IsNullOrWhiteSpace(opts.StatusFile))
                {
                    WriteSilentStatus(opts.StatusFile, false, dir, ex.Message, opts.DidRollback, opts.SilentLogs);
                    opts.StatusWritten = true;
                }
                if (stoppedProcesses && opts.LaunchAfterInstall)
                {
                    try
                    {
                        string prevExe = Path.Combine(dir, "qoder2api.exe");
                        if (File.Exists(prevExe))
                        {
                            onLog("正在重新拉起回滚后的 qoder2api…");
                            ProcessStartInfo relaunch = new ProcessStartInfo(prevExe);
                            relaunch.WorkingDirectory = dir;
                            string safeArgs = SanitizeLaunchArgs(opts.LaunchArgs);
                            if (!string.IsNullOrEmpty(safeArgs)) relaunch.Arguments = safeArgs;
                            relaunch.UseShellExecute = true;
                            Process.Start(relaunch);
                        }
                    }
                    catch { }
                }
                throw;
            }
            finally
            {
                try { if (Directory.Exists(stagingDir)) SafeDeleteDir(stagingDir); } catch { }
                try { if (Directory.Exists(rollbackDir)) SafeDeleteDir(rollbackDir); } catch { }
            }
        }
    }

    internal static class GfxHelper
    {
        public static GraphicsPath CreateRoundedRect(RectangleF bounds, float radius)
        {
            GraphicsPath path = new GraphicsPath();
            float r = Math.Max(0f, Math.Min(radius, Math.Min(bounds.Width, bounds.Height) / 2f));
            if (r <= 0.5f)
            {
                path.AddRectangle(bounds);
                return path;
            }
            float d = r * 2f;
            path.AddArc(bounds.X, bounds.Y, d, d, 180f, 90f);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270f, 90f);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0f, 90f);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90f, 90f);
            path.CloseFigure();
            return path;
        }
    }

    internal sealed class RoundedPanel : Panel
    {
        public Color FillColor = Color.FromArgb(19, 24, 35);
        public Color BorderColor = Color.FromArgb(35, 43, 59);
        public int CornerRadius = 10;

        public RoundedPanel()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);
            BackColor = FillColor;
        }

        protected override void OnPaintBackground(PaintEventArgs e) { }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Color parentBg = Parent != null ? Parent.BackColor : Color.FromArgb(11, 14, 20);
            g.SmoothingMode = SmoothingMode.None;
            using (SolidBrush bg = new SolidBrush(parentBg))
            {
                g.FillRectangle(bg, ClientRectangle);
            }
            g.SmoothingMode = SmoothingMode.AntiAlias;
            RectangleF rect = new RectangleF(0.5f, 0.5f, Width - 1.5f, Height - 1.5f);
            using (GraphicsPath path = GfxHelper.CreateRoundedRect(rect, CornerRadius))
            {
                using (SolidBrush fill = new SolidBrush(FillColor))
                {
                    g.FillPath(fill, path);
                }
                if (BorderColor.A > 0)
                {
                    using (Pen pen = new Pen(BorderColor, 1f))
                    {
                        g.DrawPath(pen, path);
                    }
                }
            }
        }
    }

    internal sealed class StyledInputBox : Control
    {
        private readonly TextBox _inner;
        private bool _focused;
        public Color FillColor = Color.FromArgb(13, 17, 26);
        public Color DisabledFillColor = Color.FromArgb(17, 21, 31);
        public Color BorderColor = Color.FromArgb(44, 54, 74);
        public Color FocusBorderColor = Color.FromArgb(59, 130, 246);
        public Color DisabledBorderColor = Color.FromArgb(32, 39, 53);
        public int CornerRadius = 6;
        public int HorizontalPadding = 10;

        public TextBox InnerTextBox { get { return _inner; } }

        public new string Text
        {
            get { return _inner.Text; }
            set { _inner.Text = value ?? ""; }
        }

        public bool UseSystemPasswordChar
        {
            get { return _inner.UseSystemPasswordChar; }
            set { _inner.UseSystemPasswordChar = value; }
        }

        public new event EventHandler TextChanged
        {
            add { _inner.TextChanged += value; }
            remove { _inner.TextChanged -= value; }
        }

        public StyledInputBox()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);
            Cursor = Cursors.IBeam;
            TabStop = false;

            _inner = new TextBox
            {
                BorderStyle = BorderStyle.None,
                BackColor = FillColor,
                ForeColor = Color.FromArgb(241, 245, 249)
            };
            _inner.GotFocus += delegate { _focused = true; Invalidate(); };
            _inner.LostFocus += delegate { _focused = false; Invalidate(); };
            Controls.Add(_inner);

            Click += delegate { if (Enabled) _inner.Focus(); };
        }

        public new void Focus()
        {
            _inner.Focus();
        }

        public void SyncTheme()
        {
            _inner.Font = Font;
            _inner.BackColor = Enabled ? FillColor : DisabledFillColor;
            _inner.ForeColor = Enabled ? ForeColor : Color.FromArgb(110, 122, 144);
            LayoutInner();
            Invalidate();
        }

        private void LayoutInner()
        {
            if (_inner == null) return;
            int pad = Math.Max(6, HorizontalPadding);
            int innerH = Math.Max(14, _inner.PreferredHeight);
            int y = Math.Max(2, (Height - innerH) / 2);
            _inner.Location = new Point(pad, y);
            _inner.Width = Math.Max(20, Width - pad * 2);
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            LayoutInner();
        }

        protected override void OnFontChanged(EventArgs e)
        {
            base.OnFontChanged(e);
            if (_inner != null) _inner.Font = Font;
            LayoutInner();
        }

        protected override void OnEnabledChanged(EventArgs e)
        {
            base.OnEnabledChanged(e);
            if (_inner != null)
            {
                _inner.Enabled = Enabled;
                _inner.BackColor = Enabled ? FillColor : DisabledFillColor;
                _inner.ForeColor = Enabled ? ForeColor : Color.FromArgb(110, 122, 144);
            }
            Invalidate();
        }

        protected override void OnPaintBackground(PaintEventArgs e) { }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Color parentBg = Parent is RoundedPanel ? ((RoundedPanel)Parent).FillColor : (Parent != null ? Parent.BackColor : Color.FromArgb(11, 14, 20));
            g.SmoothingMode = SmoothingMode.None;
            using (SolidBrush pbg = new SolidBrush(parentBg))
            {
                g.FillRectangle(pbg, ClientRectangle);
            }
            g.SmoothingMode = SmoothingMode.AntiAlias;

            RectangleF rect = new RectangleF(0.5f, 0.5f, Width - 1.5f, Height - 1.5f);
            Color fill = Enabled ? FillColor : DisabledFillColor;
            Color border = !Enabled ? DisabledBorderColor : (_focused ? FocusBorderColor : BorderColor);
            float borderW = (_focused && Enabled) ? 1.5f : 1f;

            using (GraphicsPath path = GfxHelper.CreateRoundedRect(rect, CornerRadius))
            {
                using (SolidBrush sb = new SolidBrush(fill))
                {
                    g.FillPath(sb, path);
                }
                using (Pen pen = new Pen(border, borderW))
                {
                    g.DrawPath(pen, path);
                }
            }
        }
    }

    internal sealed class ModernButton : Control
    {
        private bool _hover;
        private bool _pressed;
        private bool _focused;

        public Color NormalBg = Color.FromArgb(30, 36, 51);
        public Color HoverBg = Color.FromArgb(40, 48, 68);
        public Color PressedBg = Color.FromArgb(24, 30, 44);
        public Color DisabledBg = Color.FromArgb(24, 29, 40);
        public Color BorderColor = Color.FromArgb(50, 59, 78);
        public Color HoverBorderColor = Color.FromArgb(71, 85, 112);
        public Color DisabledFg = Color.FromArgb(100, 112, 134);
        public int CornerRadius = 6;
        public bool DrawBorder = true;

        public ModernButton()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw | ControlStyles.Selectable, true);
            TabStop = true;
            Cursor = Cursors.Hand;
        }

        protected override void OnMouseEnter(EventArgs e) { base.OnMouseEnter(e); _hover = true; Invalidate(); }
        protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); _hover = false; _pressed = false; Invalidate(); }
        protected override void OnMouseDown(MouseEventArgs e) { base.OnMouseDown(e); if (e.Button == MouseButtons.Left && Enabled) { _pressed = true; Focus(); Invalidate(); } }
        protected override void OnMouseUp(MouseEventArgs e) { base.OnMouseUp(e); _pressed = false; Invalidate(); }
        protected override void OnGotFocus(EventArgs e) { base.OnGotFocus(e); _focused = true; Invalidate(); }
        protected override void OnLostFocus(EventArgs e) { base.OnLostFocus(e); _focused = false; Invalidate(); }
        protected override void OnTextChanged(EventArgs e) { base.OnTextChanged(e); Invalidate(); }
        protected override void OnEnabledChanged(EventArgs e) { base.OnEnabledChanged(e); Cursor = Enabled ? Cursors.Hand : Cursors.Default; Invalidate(); }

        protected override void OnKeyDown(KeyEventArgs e)
        {
            base.OnKeyDown(e);
            if (Enabled && (e.KeyCode == Keys.Space || e.KeyCode == Keys.Enter))
            {
                OnClick(EventArgs.Empty);
                e.Handled = true;
            }
        }

        protected override void OnPaintBackground(PaintEventArgs e) { }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Color parentBg = Parent is RoundedPanel ? ((RoundedPanel)Parent).FillColor : (Parent != null ? Parent.BackColor : Color.FromArgb(11, 14, 20));
            g.SmoothingMode = SmoothingMode.None;
            using (SolidBrush pbg = new SolidBrush(parentBg))
            {
                g.FillRectangle(pbg, ClientRectangle);
            }
            g.SmoothingMode = SmoothingMode.AntiAlias;

            RectangleF rect = new RectangleF(0.5f, 0.5f, Width - 1.5f, Height - 1.5f);
            Color fill = !Enabled ? DisabledBg : (_pressed ? PressedBg : (_hover ? HoverBg : NormalBg));
            Color fg = Enabled ? ForeColor : DisabledFg;

            using (GraphicsPath path = GfxHelper.CreateRoundedRect(rect, CornerRadius))
            {
                using (SolidBrush sb = new SolidBrush(fill))
                {
                    g.FillPath(sb, path);
                }
                if (DrawBorder || _focused)
                {
                    Color bc = _focused ? Color.FromArgb(96, 165, 250) : (_hover && Enabled ? HoverBorderColor : BorderColor);
                    using (Pen pen = new Pen(bc, _focused ? 1.5f : 1f))
                    {
                        g.DrawPath(pen, path);
                    }
                }
            }

            TextRenderer.DrawText(
                g,
                Text,
                Font,
                ClientRectangle,
                fg,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix
            );
        }
    }

    internal sealed class ModernCheckBox : Control
    {
        private bool _checked;
        private bool _hover;
        private bool _focused;

        public int BoxSize = 16;
        public int Gap = 8;
        public Color CheckedFill = Color.FromArgb(37, 99, 235);
        public Color CheckedHoverFill = Color.FromArgb(59, 130, 246);
        public Color UncheckedFill = Color.FromArgb(13, 17, 26);
        public Color UncheckedBorder = Color.FromArgb(71, 85, 105);
        public Color HoverBorder = Color.FromArgb(96, 165, 250);

        public event EventHandler CheckedChanged;

        public bool Checked
        {
            get { return _checked; }
            set
            {
                if (_checked == value) return;
                _checked = value;
                Invalidate();
                EventHandler handler = CheckedChanged;
                if (handler != null) handler(this, EventArgs.Empty);
            }
        }

        public ModernCheckBox()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw | ControlStyles.Selectable, true);
            TabStop = true;
            Cursor = Cursors.Hand;
        }

        public int MeasureNeededWidth()
        {
            Size sz = TextRenderer.MeasureText(Text ?? "", Font, new Size(int.MaxValue, int.MaxValue), TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix | TextFormatFlags.NoPadding);
            return BoxSize + Gap + sz.Width + 6;
        }

        protected override void OnClick(EventArgs e)
        {
            base.OnClick(e);
            if (!Enabled) return;
            Focus();
            Checked = !Checked;
        }

        protected override void OnKeyDown(KeyEventArgs e)
        {
            base.OnKeyDown(e);
            if (Enabled && e.KeyCode == Keys.Space)
            {
                Checked = !Checked;
                e.Handled = true;
            }
        }

        protected override void OnMouseEnter(EventArgs e) { base.OnMouseEnter(e); _hover = true; Invalidate(); }
        protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); _hover = false; Invalidate(); }
        protected override void OnGotFocus(EventArgs e) { base.OnGotFocus(e); _focused = true; Invalidate(); }
        protected override void OnLostFocus(EventArgs e) { base.OnLostFocus(e); _focused = false; Invalidate(); }
        protected override void OnEnabledChanged(EventArgs e) { base.OnEnabledChanged(e); Cursor = Enabled ? Cursors.Hand : Cursors.Default; Invalidate(); }

        protected override void OnPaintBackground(PaintEventArgs e) { }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Color parentBg = Parent is RoundedPanel ? ((RoundedPanel)Parent).FillColor : (Parent != null ? Parent.BackColor : Color.FromArgb(11, 14, 20));
            g.SmoothingMode = SmoothingMode.None;
            using (SolidBrush pbg = new SolidBrush(parentBg))
            {
                g.FillRectangle(pbg, ClientRectangle);
            }
            g.SmoothingMode = SmoothingMode.AntiAlias;

            float boxY = (Height - BoxSize) / 2.0f;
            RectangleF boxRect = new RectangleF(1f, boxY, BoxSize, BoxSize);
            float radius = Math.Max(3f, BoxSize * 0.24f);

            using (GraphicsPath path = GfxHelper.CreateRoundedRect(boxRect, radius))
            {
                if (_checked)
                {
                    Color fill = !Enabled ? Color.FromArgb(40, 56, 86) : (_hover ? CheckedHoverFill : CheckedFill);
                    using (SolidBrush sb = new SolidBrush(fill))
                    {
                        g.FillPath(sb, path);
                    }
                    if (_focused)
                    {
                        using (Pen fp = new Pen(HoverBorder, 1.5f))
                        {
                            g.DrawPath(fp, path);
                        }
                    }
                    using (Pen tickPen = new Pen(Enabled ? Color.White : Color.FromArgb(160, 175, 200), Math.Max(1.8f, BoxSize * 0.13f)))
                    {
                        tickPen.StartCap = LineCap.Round;
                        tickPen.EndCap = LineCap.Round;
                        tickPen.LineJoin = LineJoin.Round;
                        PointF p1 = new PointF(boxRect.X + BoxSize * 0.24f, boxRect.Y + BoxSize * 0.52f);
                        PointF p2 = new PointF(boxRect.X + BoxSize * 0.43f, boxRect.Y + BoxSize * 0.72f);
                        PointF p3 = new PointF(boxRect.X + BoxSize * 0.77f, boxRect.Y + BoxSize * 0.30f);
                        g.DrawLines(tickPen, new[] { p1, p2, p3 });
                    }
                }
                else
                {
                    using (SolidBrush sb = new SolidBrush(UncheckedFill))
                    {
                        g.FillPath(sb, path);
                    }
                    Color bc = !Enabled ? Color.FromArgb(44, 52, 68) : ((_hover || _focused) ? HoverBorder : UncheckedBorder);
                    using (Pen bp = new Pen(bc, (_focused || _hover) ? 1.4f : 1.1f))
                    {
                        g.DrawPath(bp, path);
                    }
                }
            }

            Rectangle textRect = new Rectangle(BoxSize + Gap + 1, 0, Math.Max(1, Width - BoxSize - Gap - 1), Height);
            Color fg = Enabled ? ForeColor : Color.FromArgb(100, 112, 134);
            TextRenderer.DrawText(
                g,
                Text,
                Font,
                textRect,
                fg,
                TextFormatFlags.Left | TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix
            );
        }
    }

    internal sealed class ModernProgressBar : Control
    {
        private int _value;
        public Color TrackColor = Color.FromArgb(24, 31, 46);
        public Color FillStart = Color.FromArgb(37, 99, 235);
        public Color FillEnd = Color.FromArgb(56, 189, 248);
        public Color CompleteStart = Color.FromArgb(22, 163, 74);
        public Color CompleteEnd = Color.FromArgb(74, 222, 128);

        public int Value
        {
            get { return _value; }
            set
            {
                int clamped = Math.Max(0, Math.Min(100, value));
                if (_value == clamped) return;
                _value = clamped;
                Invalidate();
            }
        }

        public ModernProgressBar()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);
        }

        protected override void OnPaintBackground(PaintEventArgs e) { }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            Color parentBg = Parent != null ? Parent.BackColor : Color.FromArgb(11, 14, 20);
            g.SmoothingMode = SmoothingMode.None;
            using (SolidBrush bg = new SolidBrush(parentBg))
            {
                g.FillRectangle(bg, ClientRectangle);
            }
            g.SmoothingMode = SmoothingMode.AntiAlias;

            RectangleF track = new RectangleF(0f, 0f, Width - 0.5f, Height - 0.5f);
            float r = Height / 2.0f;
            using (GraphicsPath trackPath = GfxHelper.CreateRoundedRect(track, r))
            {
                using (SolidBrush tb = new SolidBrush(TrackColor))
                {
                    g.FillPath(tb, trackPath);
                }

                if (_value > 0)
                {
                    float fillW = Math.Max(Height, (Width - 0.5f) * (_value / 100.0f));
                    RectangleF fillRect = new RectangleF(0f, 0f, Math.Min(Width - 0.5f, fillW), Height - 0.5f);
                    using (GraphicsPath fillPath = GfxHelper.CreateRoundedRect(fillRect, r))
                    using (LinearGradientBrush lgb = new LinearGradientBrush(
                        new PointF(0f, 0f),
                        new PointF(Math.Max(1f, fillRect.Width), 0f),
                        _value >= 100 ? CompleteStart : FillStart,
                        _value >= 100 ? CompleteEnd : FillEnd))
                    {
                        g.FillPath(lgb, fillPath);
                    }
                }
            }
        }
    }

    internal sealed class SetupForm : Form
    {
        private readonly Color BgMain = Color.FromArgb(11, 14, 20);
        private readonly Color BgHeaderTop = Color.FromArgb(19, 25, 38);
        private readonly Color BgHeaderBot = Color.FromArgb(14, 19, 30);
        private readonly Color BgCard = Color.FromArgb(19, 24, 35);
        private readonly Color BgInput = Color.FromArgb(13, 17, 26);
        private readonly Color BorderCol = Color.FromArgb(35, 43, 59);
        private readonly Color TextPrimary = Color.FromArgb(241, 245, 249);
        private readonly Color TextSecondary = Color.FromArgb(203, 213, 225);
        private readonly Color TextMuted = Color.FromArgb(139, 152, 174);
        private readonly Color AccentBlue = Color.FromArgb(96, 165, 250);
        private readonly Color AccentPrimary = Color.FromArgb(37, 99, 235);
        private readonly Color AccentPrimaryHover = Color.FromArgb(59, 130, 246);
        private readonly Color AccentPrimaryPress = Color.FromArgb(29, 78, 216);
        private readonly Color AccentGreen = Color.FromArgb(22, 163, 74);
        private readonly Color AccentGreenHover = Color.FromArgb(34, 197, 94);
        private readonly Color AccentGreenPress = Color.FromArgb(21, 128, 61);
        private readonly Color TextGreen = Color.FromArgb(74, 222, 128);
        private readonly Color TextAmber = Color.FromArgb(251, 191, 36);
        private readonly Color TextRed = Color.FromArgb(248, 113, 113);

        private readonly float _dpi;
        private Bitmap _headerIconBmp;

        private StyledInputBox _txtDir;
        private ModernButton _btnBrowse;
        private Label _lblModeHint;
        private RoundedPanel _pnlPassword;
        private Panel _pnlPwInputs;
        private Label _lblPwPreserved;
        private StyledInputBox _txtPass;
        private StyledInputBox _txtPassConfirm;
        private ModernCheckBox _chkShowPass;
        private Label _lblPassMatch;
        private ModernButton _btnGenPass;
        private ModernCheckBox _chkDesktop;
        private ModernCheckBox _chkStartMenu;
        private ModernCheckBox _chkLaunch;
        private ModernProgressBar _progress;
        private Label _lblStatus;
        private Label _lblPercent;
        private TextBox _txtLog;
        private ModernButton _btnInstall;
        private ModernButton _btnClose;

        private bool _installing;
        private bool _finished;

        private int S(int logicalPx)
        {
            return (int)Math.Round(logicalPx * _dpi);
        }

        public SetupForm()
        {
            _dpi = Native.GetDpiScale(IntPtr.Zero);
            if (_dpi < 1.0f) _dpi = 1.0f;
            if (_dpi > 3.0f) _dpi = 3.0f;

            Text = "qoder2api v" + InstallerCore.AppVersion + " 安装向导";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            AutoScaleMode = AutoScaleMode.None;
            DoubleBuffered = true;
            ClientSize = new Size(S(636), S(564));
            BackColor = BgMain;
            ForeColor = TextPrimary;
            Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular);

            try
            {
                Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (Icon != null) _headerIconBmp = Icon.ToBitmap();
            }
            catch { }

            BuildUi();
            HandleCreated += delegate
            {
                Native.ApplyDarkTitleBar(Handle, BgHeaderTop, BorderCol);
                if (_txtLog != null && _txtLog.IsHandleCreated)
                {
                    Native.EnableDarkScrollbar(_txtLog.Handle);
                }
            };
            RefreshTargetMode();
            UpdatePasswordIndicator();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && _headerIconBmp != null)
            {
                _headerIconBmp.Dispose();
                _headerIconBmp = null;
            }
            base.Dispose(disposing);
        }

        private void BuildUi()
        {
            int W = S(636);
            int M = S(24);
            int CW = W - M * 2; // S(588)

            // 1. Branded gradient header
            Panel header = new Panel
            {
                Location = new Point(0, 0),
                Size = new Size(W, S(78)),
                BackColor = BgHeaderTop
            };
            header.Paint += delegate (object s, PaintEventArgs pe)
            {
                Graphics g = pe.Graphics;
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.InterpolationMode = InterpolationMode.HighQualityBicubic;

                using (LinearGradientBrush bg = new LinearGradientBrush(
                    new Point(0, 0), new Point(0, header.Height), BgHeaderTop, BgHeaderBot))
                {
                    g.FillRectangle(bg, header.ClientRectangle);
                }

                // Subtle bottom separator
                using (Pen sep = new Pen(BorderCol, 1f))
                {
                    g.DrawLine(sep, 0, header.Height - 1, header.Width, header.Height - 1);
                }

                // App icon badge
                int iconBox = S(44);
                RectangleF badgeRect = new RectangleF(M, S(17), iconBox, iconBox);
                using (GraphicsPath bp = GfxHelper.CreateRoundedRect(badgeRect, S(10)))
                {
                    using (SolidBrush bb = new SolidBrush(Color.FromArgb(24, 34, 54)))
                    {
                        g.FillPath(bb, bp);
                    }
                    using (Pen bpen = new Pen(Color.FromArgb(46, 66, 102), 1f))
                    {
                        g.DrawPath(bpen, bp);
                    }
                }
                if (_headerIconBmp != null)
                {
                    int pad = S(6);
                    g.DrawImage(_headerIconBmp, new Rectangle(M + pad, S(17) + pad, iconBox - pad * 2, iconBox - pad * 2));
                }

                // Title + version pill
                int textX = M + iconBox + S(14);
                string titleText = "qoder2api";
                string verText = "v" + InstallerCore.AppVersion;
                using (Font titleFont = new Font("Microsoft YaHei UI", 14.5f, FontStyle.Bold))
                using (Font verFont = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Bold))
                using (Font subFont = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular))
                using (Font tagFont = new Font("Microsoft YaHei UI", 8.2f, FontStyle.Regular))
                {
                    Size titleSz = TextRenderer.MeasureText(g, titleText, titleFont, new Size(int.MaxValue, int.MaxValue), TextFormatFlags.NoPadding);
                    TextRenderer.DrawText(g, titleText, titleFont, new Point(textX, S(15)), TextPrimary, TextFormatFlags.NoPadding);

                    // Version pill
                    Size verSz = TextRenderer.MeasureText(g, verText, verFont, new Size(int.MaxValue, int.MaxValue), TextFormatFlags.NoPadding);
                    int pillW = verSz.Width + S(14);
                    int pillH = Math.Max(verSz.Height + S(4), S(20));
                    int pillX = textX + titleSz.Width + S(10);
                    int pillY = S(15) + Math.Max(0, (titleSz.Height - pillH) / 2);
                    RectangleF pillRect = new RectangleF(pillX, pillY, pillW, pillH);
                    using (GraphicsPath pp = GfxHelper.CreateRoundedRect(pillRect, pillH / 2f))
                    {
                        using (SolidBrush pb = new SolidBrush(Color.FromArgb(22, 36, 64)))
                        {
                            g.FillPath(pb, pp);
                        }
                        using (Pen ppen = new Pen(Color.FromArgb(37, 64, 110), 1f))
                        {
                            g.DrawPath(ppen, pp);
                        }
                    }
                    TextRenderer.DrawText(g, verText, verFont, Rectangle.Round(pillRect), AccentBlue,
                        TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine);

                    // Subtitle
                    TextRenderer.DrawText(g, "内置 Python 3.12 免安装运行时 · 零环境依赖 · 开箱即用", subFont,
                        new Point(textX, S(46)), TextMuted, TextFormatFlags.NoPadding);

                    // Top-right subtle badge
                    string rightTag = "单文件离线安装包";
                    Size tagSz = TextRenderer.MeasureText(g, rightTag, tagFont, new Size(int.MaxValue, int.MaxValue), TextFormatFlags.NoPadding);
                    TextRenderer.DrawText(g, rightTag, tagFont, new Point(W - M - tagSz.Width, S(20)),
                        Color.FromArgb(100, 116, 139), TextFormatFlags.NoPadding);
                }
            };
            Controls.Add(header);

            int y = S(92);

            // 2. Card 1: Install directory
            RoundedPanel cardDir = new RoundedPanel
            {
                Location = new Point(M, y),
                Size = new Size(CW, S(104)),
                FillColor = BgCard,
                BorderColor = BorderCol,
                CornerRadius = S(10)
            };

            Label lblDirTitle = new Label
            {
                Text = "安装目录",
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Bold),
                ForeColor = TextPrimary,
                BackColor = BgCard,
                Location = new Point(S(16), S(12)),
                Size = new Size(S(160), S(20)),
                TextAlign = ContentAlignment.MiddleLeft
            };
            Label lblDirMeta = new Label
            {
                Text = "用户级安装 · 无需管理员权限",
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                ForeColor = TextMuted,
                BackColor = BgCard,
                Location = new Point(S(240), S(12)),
                Size = new Size(CW - S(256), S(20)),
                TextAlign = ContentAlignment.MiddleRight
            };

            int browseW = S(84);
            int inputH = S(34);
            _txtDir = new StyledInputBox
            {
                Location = new Point(S(16), S(38)),
                Size = new Size(CW - S(32) - browseW - S(10), inputH),
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular),
                ForeColor = TextPrimary,
                FillColor = BgInput,
                CornerRadius = S(6),
                HorizontalPadding = S(10),
                Text = InstallOptions.DefaultInstallDir()
            };
            _txtDir.SyncTheme();
            _txtDir.InnerTextBox.SelectionStart = 0;
            _txtDir.InnerTextBox.SelectionLength = 0;
            _txtDir.TextChanged += delegate { RefreshTargetMode(); };

            _btnBrowse = new ModernButton
            {
                Text = "浏览…",
                Location = new Point(CW - S(16) - browseW, S(38)),
                Size = new Size(browseW, inputH),
                Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular),
                ForeColor = TextPrimary,
                CornerRadius = S(6)
            };
            _btnBrowse.Click += OnBrowseClick;

            _lblModeHint = new Label
            {
                Location = new Point(S(16), S(77)),
                Size = new Size(CW - S(32), S(20)),
                ForeColor = AccentBlue,
                BackColor = BgCard,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleLeft
            };

            cardDir.Controls.Add(lblDirTitle);
            cardDir.Controls.Add(lblDirMeta);
            cardDir.Controls.Add(_txtDir);
            cardDir.Controls.Add(_btnBrowse);
            cardDir.Controls.Add(_lblModeHint);
            Controls.Add(cardDir);
            y += cardDir.Height + S(12);

            // 3. Card 2: Panel login password
            _pnlPassword = new RoundedPanel
            {
                Location = new Point(M, y),
                Size = new Size(CW, S(132)),
                FillColor = BgCard,
                BorderColor = BorderCol,
                CornerRadius = S(10)
            };

            Font pwHeadFont = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Bold);
            Size pwHeadSz = TextRenderer.MeasureText("设置面板登录密码", pwHeadFont, new Size(int.MaxValue, int.MaxValue), TextFormatFlags.NoPadding);
            Label lblPwHead = new Label
            {
                Text = "设置面板登录密码",
                Font = pwHeadFont,
                ForeColor = TextPrimary,
                BackColor = BgCard,
                Location = new Point(S(16), S(12)),
                Size = new Size(pwHeadSz.Width + S(6), S(24)),
                TextAlign = ContentAlignment.MiddleLeft
            };
            Label lblPwSub = new Label
            {
                Text = "首次安装必填 · 至少 12 位",
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                ForeColor = TextMuted,
                BackColor = BgCard,
                Location = new Point(S(16) + pwHeadSz.Width + S(10), S(12)),
                Size = new Size(S(240), S(24)),
                TextAlign = ContentAlignment.MiddleLeft
            };

            int genW = S(128);
            _btnGenPass = new ModernButton
            {
                Text = "随机生成并复制",
                Location = new Point(CW - S(16) - genW, S(10)),
                Size = new Size(genW, S(28)),
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                ForeColor = AccentBlue,
                NormalBg = Color.FromArgb(20, 32, 56),
                HoverBg = Color.FromArgb(28, 45, 78),
                PressedBg = Color.FromArgb(16, 26, 46),
                BorderColor = Color.FromArgb(37, 64, 110),
                HoverBorderColor = Color.FromArgb(59, 130, 246),
                CornerRadius = S(6)
            };
            _btnGenPass.Click += OnGeneratePassword;

            // Inputs container (swapped cleanly with preserved banner on upgrades)
            _pnlPwInputs = new Panel
            {
                Location = new Point(S(16), S(44)),
                Size = new Size(CW - S(32), S(78)),
                BackColor = BgCard
            };

            int lblW = S(74);
            int rightColW = S(78);
            int pwBoxW = _pnlPwInputs.Width - lblW - rightColW - S(16);

            Label lblP1 = new Label
            {
                Text = "登录密码",
                ForeColor = TextSecondary,
                BackColor = BgCard,
                Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular),
                Location = new Point(0, 0),
                Size = new Size(lblW, inputH),
                TextAlign = ContentAlignment.MiddleLeft
            };
            _txtPass = new StyledInputBox
            {
                Location = new Point(lblW + S(4), 0),
                Size = new Size(pwBoxW, inputH),
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular),
                ForeColor = TextPrimary,
                FillColor = BgInput,
                CornerRadius = S(6),
                HorizontalPadding = S(10),
                UseSystemPasswordChar = true
            };
            _txtPass.SyncTheme();
            _txtPass.TextChanged += delegate { UpdatePasswordIndicator(); };

            _chkShowPass = new ModernCheckBox
            {
                Text = "显示",
                Location = new Point(lblW + S(4) + pwBoxW + S(12), S(5)),
                Size = new Size(rightColW, S(24)),
                Font = new Font("Microsoft YaHei UI", 8.8f, FontStyle.Regular),
                ForeColor = TextSecondary,
                BoxSize = S(15),
                Gap = S(6)
            };
            _chkShowPass.CheckedChanged += delegate
            {
                bool hide = !_chkShowPass.Checked;
                _txtPass.UseSystemPasswordChar = hide;
                _txtPassConfirm.UseSystemPasswordChar = hide;
            };

            int row2Y = S(42);
            Label lblP2 = new Label
            {
                Text = "确认密码",
                ForeColor = TextSecondary,
                BackColor = BgCard,
                Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular),
                Location = new Point(0, row2Y),
                Size = new Size(lblW, inputH),
                TextAlign = ContentAlignment.MiddleLeft
            };
            _txtPassConfirm = new StyledInputBox
            {
                Location = new Point(lblW + S(4), row2Y),
                Size = new Size(pwBoxW, inputH),
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular),
                ForeColor = TextPrimary,
                FillColor = BgInput,
                CornerRadius = S(6),
                HorizontalPadding = S(10),
                UseSystemPasswordChar = true
            };
            _txtPassConfirm.SyncTheme();
            _txtPassConfirm.TextChanged += delegate { UpdatePasswordIndicator(); };

            _lblPassMatch = new Label
            {
                Text = "",
                ForeColor = TextMuted,
                BackColor = BgCard,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                Location = new Point(lblW + S(4) + pwBoxW + S(12), row2Y),
                Size = new Size(rightColW, inputH),
                TextAlign = ContentAlignment.MiddleLeft
            };

            _pnlPwInputs.Controls.Add(lblP1);
            _pnlPwInputs.Controls.Add(_txtPass);
            _pnlPwInputs.Controls.Add(_chkShowPass);
            _pnlPwInputs.Controls.Add(lblP2);
            _pnlPwInputs.Controls.Add(_txtPassConfirm);
            _pnlPwInputs.Controls.Add(_lblPassMatch);

            _lblPwPreserved = new Label
            {
                Text = "✓  已检测到现有面板密码配置，覆盖升级将自动保留原密码、账号与 API Key，无需重复填写。",
                Location = new Point(S(16), S(54)),
                Size = new Size(CW - S(32), S(52)),
                ForeColor = TextGreen,
                BackColor = Color.FromArgb(16, 41, 29),
                Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleLeft,
                Padding = new Padding(S(12), 0, S(12), 0),
                Visible = false
            };

            _pnlPassword.Controls.Add(lblPwHead);
            _pnlPassword.Controls.Add(lblPwSub);
            _pnlPassword.Controls.Add(_btnGenPass);
            _pnlPassword.Controls.Add(_pnlPwInputs);
            _pnlPassword.Controls.Add(_lblPwPreserved);
            Controls.Add(_pnlPassword);
            y += _pnlPassword.Height + S(12);

            // 4. Options strip (3 evenly spaced custom dark checkboxes, measured so zero overlap at any DPI)
            RoundedPanel cardOpts = new RoundedPanel
            {
                Location = new Point(M, y),
                Size = new Size(CW, S(40)),
                FillColor = BgCard,
                BorderColor = BorderCol,
                CornerRadius = S(8)
            };

            Font optFont = new Font("Microsoft YaHei UI", 9f, FontStyle.Regular);
            _chkDesktop = new ModernCheckBox
            {
                Text = "创建桌面快捷方式",
                Checked = true,
                Font = optFont,
                ForeColor = TextPrimary,
                BoxSize = S(16),
                Gap = S(8)
            };
            _chkStartMenu = new ModernCheckBox
            {
                Text = "创建开始菜单快捷方式",
                Checked = true,
                Font = optFont,
                ForeColor = TextPrimary,
                BoxSize = S(16),
                Gap = S(8)
            };
            _chkLaunch = new ModernCheckBox
            {
                Text = "安装后立即启动",
                Checked = true,
                Font = optFont,
                ForeColor = TextPrimary,
                BoxSize = S(16),
                Gap = S(8)
            };

            int w1 = _chkDesktop.MeasureNeededWidth();
            int w2 = _chkStartMenu.MeasureNeededWidth();
            int w3 = _chkLaunch.MeasureNeededWidth();
            int availOpts = CW - S(32);
            int spare = Math.Max(S(16), (availOpts - w1 - w2 - w3) / 2);
            int optY = S(8);
            int optH = S(24);
            _chkDesktop.SetBounds(S(16), optY, w1, optH);
            _chkStartMenu.SetBounds(S(16) + w1 + spare, optY, w2, optH);
            _chkLaunch.SetBounds(S(16) + w1 + spare + w2 + spare, optY, Math.Min(w3, CW - S(16) - (S(16) + w1 + spare + w2 + spare)), optH);

            cardOpts.Controls.Add(_chkDesktop);
            cardOpts.Controls.Add(_chkStartMenu);
            cardOpts.Controls.Add(_chkLaunch);
            Controls.Add(cardOpts);
            y += cardOpts.Height + S(12);

            // 5. Status + sleek progress bar + dark rounded log viewer
            _lblStatus = new Label
            {
                Text = "就绪，点击「立即安装」开始。",
                Location = new Point(M, y),
                Size = new Size(CW - S(64), S(20)),
                ForeColor = TextSecondary,
                BackColor = BgMain,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleLeft
            };
            _lblPercent = new Label
            {
                Text = "0%",
                Location = new Point(M + CW - S(60), y),
                Size = new Size(S(60), S(20)),
                ForeColor = TextMuted,
                BackColor = BgMain,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Bold),
                TextAlign = ContentAlignment.MiddleRight
            };
            Controls.Add(_lblStatus);
            Controls.Add(_lblPercent);
            y += S(24);

            _progress = new ModernProgressBar
            {
                Location = new Point(M, y),
                Size = new Size(CW, S(8)),
                Value = 0
            };
            Controls.Add(_progress);
            y += S(16);

            RoundedPanel cardLog = new RoundedPanel
            {
                Location = new Point(M, y),
                Size = new Size(CW, S(62)),
                FillColor = BgInput,
                BackColor = BgInput,
                BorderColor = BorderCol,
                CornerRadius = S(8)
            };
            _txtLog = new TextBox
            {
                Location = new Point(S(10), S(8)),
                Size = new Size(CW - S(20), S(46)),
                Multiline = true,
                ReadOnly = true,
                ScrollBars = ScrollBars.Vertical,
                BackColor = BgInput,
                ForeColor = TextMuted,
                BorderStyle = BorderStyle.None,
                Font = new Font("Consolas", 8.5f, FontStyle.Regular)
            };
            _txtLog.HandleCreated += delegate { Native.EnableDarkScrollbar(_txtLog.Handle); };
            cardLog.Controls.Add(_txtLog);
            Controls.Add(cardLog);
            y += cardLog.Height + S(14);

            // 6. Footer action bar (positioned dynamically from flow y so bottom spacing never collapses)
            Panel footer = new Panel
            {
                Location = new Point(0, y),
                Size = new Size(W, S(56)),
                BackColor = BgHeaderBot
            };
            footer.Paint += delegate (object s, PaintEventArgs pe)
            {
                using (Pen sep = new Pen(BorderCol, 1f))
                {
                    pe.Graphics.DrawLine(sep, 0, 0, footer.Width, 0);
                }
            };

            Label lblFooterNote = new Label
            {
                Text = "支持覆盖升级 · 自动保留账号配置与历史日志",
                Location = new Point(M, S(18)),
                Size = new Size(S(330), S(20)),
                ForeColor = TextMuted,
                BackColor = BgHeaderBot,
                Font = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleLeft
            };

            int closeW = S(86);
            int installW = S(124);
            int btnH = S(36);
            int btnY = S(10);

            _btnClose = new ModernButton
            {
                Text = "取消",
                Location = new Point(W - M - installW - S(10) - closeW, btnY),
                Size = new Size(closeW, btnH),
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular),
                ForeColor = TextSecondary,
                CornerRadius = S(6)
            };
            _btnClose.Click += delegate { if (!_installing) Close(); };

            _btnInstall = new ModernButton
            {
                Text = "立即安装",
                Location = new Point(W - M - installW, btnY),
                Size = new Size(installW, btnH),
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Bold),
                ForeColor = Color.White,
                NormalBg = AccentPrimary,
                HoverBg = AccentPrimaryHover,
                PressedBg = AccentPrimaryPress,
                DrawBorder = false,
                CornerRadius = S(6)
            };
            _btnInstall.Click += OnInstallClick;

            footer.Controls.Add(lblFooterNote);
            footer.Controls.Add(_btnClose);
            footer.Controls.Add(_btnInstall);
            Controls.Add(footer);
            ClientSize = new Size(W, y + footer.Height);
        }

        private void UpdatePasswordIndicator()
        {
            if (_lblPassMatch == null) return;
            string p1 = _txtPass.Text ?? "";
            string p2 = _txtPassConfirm.Text ?? "";
            if (p1.Length == 0 && p2.Length == 0)
            {
                _lblPassMatch.Text = "";
                _lblPassMatch.ForeColor = TextMuted;
            }
            else if (p1.Length < 12)
            {
                _lblPassMatch.Text = "差 " + (12 - p1.Length) + " 位";
                _lblPassMatch.ForeColor = TextAmber;
            }
            else if (p2.Length == 0)
            {
                _lblPassMatch.Text = "请确认";
                _lblPassMatch.ForeColor = TextMuted;
            }
            else if (string.Equals(p1, p2, StringComparison.Ordinal))
            {
                _lblPassMatch.Text = "✓ 一致";
                _lblPassMatch.ForeColor = TextGreen;
            }
            else
            {
                _lblPassMatch.Text = "✗ 不一致";
                _lblPassMatch.ForeColor = TextRed;
            }
        }

        private void RefreshTargetMode()
        {
            if (_installing || _finished) return;
            string dir = (_txtDir.Text ?? "").Trim();
            bool hasExisting = InstallerCore.IsExistingInstall(dir);
            bool hasPassword = InstallerCore.HasExistingPanelPassword(dir);

            if (hasExisting && hasPassword)
            {
                _lblModeHint.Text = "● 检测到已有安装与密码：将执行平滑升级，完整保留账号、密码、密钥与日志。";
                _lblModeHint.ForeColor = TextGreen;
                _pnlPwInputs.Visible = false;
                _btnGenPass.Visible = false;
                _lblPwPreserved.Visible = true;
                _btnInstall.Text = "立即升级";
            }
            else if (hasExisting)
            {
                _lblModeHint.Text = "● 检测到已有目录但尚未设置面板密码：升级将保留数据并写入下方密码。";
                _lblModeHint.ForeColor = TextAmber;
                _pnlPwInputs.Visible = true;
                _btnGenPass.Visible = true;
                _lblPwPreserved.Visible = false;
                _pnlPassword.Enabled = true;
                _btnInstall.Text = "立即升级";
            }
            else
            {
                _lblModeHint.Text = "● 全新安装：内置完整 Python 3.12 运行时与 WebUI，无需本机安装 Python。";
                _lblModeHint.ForeColor = AccentBlue;
                _pnlPwInputs.Visible = true;
                _btnGenPass.Visible = true;
                _lblPwPreserved.Visible = false;
                _pnlPassword.Enabled = true;
                _btnInstall.Text = "立即安装";
            }
        }

        private void OnBrowseClick(object sender, EventArgs e)
        {
            using (FolderBrowserDialog dlg = new FolderBrowserDialog())
            {
                dlg.Description = "选择 qoder2api 安装目录";
                if (Directory.Exists(_txtDir.Text)) dlg.SelectedPath = _txtDir.Text;
                if (dlg.ShowDialog(this) == DialogResult.OK && !string.IsNullOrWhiteSpace(dlg.SelectedPath))
                {
                    string chosen = dlg.SelectedPath;
                    if (!chosen.EndsWith("qoder2api", StringComparison.OrdinalIgnoreCase)
                        && !InstallerCore.IsExistingInstall(chosen))
                    {
                        chosen = Path.Combine(chosen, "qoder2api");
                    }
                    _txtDir.Text = chosen;
                    _txtDir.InnerTextBox.SelectionStart = 0;
                    _txtDir.InnerTextBox.SelectionLength = 0;
                }
            }
        }

        private void OnGeneratePassword(object sender, EventArgs e)
        {
            string pw = InstallerCore.GenerateStrongPassword(16);
            _txtPass.Text = pw;
            _txtPassConfirm.Text = pw;
            _chkShowPass.Checked = true;
            try { Clipboard.SetText(pw); } catch { }
            AppendLog("已生成 16 位随机高强度面板密码并复制到剪贴板，请妥善保存。");
        }

        private void AppendLog(string line)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<string>(AppendLog), line);
                return;
            }
            _txtLog.AppendText("[" + DateTime.Now.ToString("HH:mm:ss") + "] " + line + Environment.NewLine);
        }

        private void SetProgress(int pct, string text)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<int, string>(SetProgress), pct, text);
                return;
            }
            int clamped = Math.Max(0, Math.Min(100, pct));
            _progress.Value = clamped;
            _lblStatus.Text = text;
            _lblPercent.Text = clamped + "%";
            _lblPercent.ForeColor = clamped >= 100 ? TextGreen : AccentBlue;
        }

        private void OnInstallClick(object sender, EventArgs e)
        {
            if (_installing) return;
            if (_finished) { Close(); return; }

            string dir = (_txtDir.Text ?? "").Trim();
            string dirError;
            if (!InstallerCore.ValidateInstallDir(dir, out dirError))
            {
                MessageBox.Show(this, dirError, "安装目录不安全", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                _txtDir.Focus();
                return;
            }

            bool needPassword = !InstallerCore.HasExistingPanelPassword(dir);
            string pw = _txtPass.Text ?? "";
            if (needPassword)
            {
                if (pw.Length < 12)
                {
                    MessageBox.Show(this, "首次安装请设置至少 12 位面板登录密码（也可点击「随机生成并复制」一键生成）。", "需要设置面板密码", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    _txtPass.Focus();
                    return;
                }
                if (pw.Trim().Equals("admin", StringComparison.OrdinalIgnoreCase))
                {
                    MessageBox.Show(this, "面板密码不能使用默认的 admin。", "密码不合法", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    _txtPass.Focus();
                    return;
                }
                if (!string.Equals(pw, _txtPassConfirm.Text ?? "", StringComparison.Ordinal))
                {
                    MessageBox.Show(this, "两次输入的密码不一致，请重新核对。", "密码不一致", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    _txtPassConfirm.Focus();
                    return;
                }
            }

            InstallOptions opts = new InstallOptions
            {
                InstallDir = dir,
                PanelPassword = needPassword ? pw : "",
                CreateDesktopShortcut = _chkDesktop.Checked,
                CreateStartMenuShortcut = _chkStartMenu.Checked,
                LaunchAfterInstall = _chkLaunch.Checked
            };

            _installing = true;
            _txtDir.Enabled = false;
            _btnBrowse.Enabled = false;
            _pnlPassword.Enabled = false;
            _btnGenPass.Enabled = false;
            _txtPass.Enabled = false;
            _txtPassConfirm.Enabled = false;
            _chkShowPass.Enabled = false;
            _chkDesktop.Enabled = false;
            _chkStartMenu.Enabled = false;
            _chkLaunch.Enabled = false;
            _btnInstall.Enabled = false;
            _btnClose.Enabled = false;

            Thread worker = new Thread(delegate ()
            {
                try
                {
                    InstallerCore.RunInstall(opts, SetProgress, AppendLog);
                    BeginInvoke(new Action(delegate ()
                    {
                        _installing = false;
                        _finished = true;
                        _btnInstall.NormalBg = AccentGreen;
                        _btnInstall.HoverBg = AccentGreenHover;
                        _btnInstall.PressedBg = AccentGreenPress;
                        _btnInstall.Text = "完成";
                        _btnInstall.Enabled = true;
                        _btnClose.Text = "关闭";
                        _btnClose.Enabled = true;
                        if (opts.LaunchAfterInstall)
                        {
                            _lblStatus.Text = "安装完成！qoder2api 已启动。";
                            _lblStatus.ForeColor = TextGreen;
                        }
                    }));
                }
                catch (Exception ex)
                {
                    AppendLog("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate ()
                    {
                        _installing = false;
                        _txtDir.Enabled = true;
                        _btnBrowse.Enabled = true;
                        _btnGenPass.Enabled = true;
                        _txtPass.Enabled = true;
                        _txtPassConfirm.Enabled = true;
                        _chkShowPass.Enabled = true;
                        _chkDesktop.Enabled = true;
                        _chkStartMenu.Enabled = true;
                        _chkLaunch.Enabled = true;
                        _btnInstall.Enabled = true;
                        _btnClose.Enabled = true;
                        RefreshTargetMode();
                        _lblStatus.Text = "安装失败：" + ex.Message;
                        _lblStatus.ForeColor = TextRed;
                        MessageBox.Show(this, "安装过程中出现错误：\r\n\r\n" + ex.Message, "安装失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    }));
                }
            });
            worker.IsBackground = true;
            worker.Start();
        }
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            Native.EnableDpiAwareness();

            bool selfTest = false;
            bool silent = false;
            bool passwordStdin = false;
            bool noShortcuts = false;
            bool noLaunch = false;
            bool noRegister = false;
            string dirArg = "";
            int waitPidArg = 0;
            string launchArgsArg = "";
            string statusFileArg = "";

            for (int i = 0; i < args.Length; i++)
            {
                string a = (args[i] ?? "").Trim();
                if (a.Equals("--self-test", StringComparison.OrdinalIgnoreCase))
                    selfTest = true;
                else if (a.Equals("--silent", StringComparison.OrdinalIgnoreCase) || a.Equals("/S", StringComparison.OrdinalIgnoreCase))
                    silent = true;
                else if (a.Equals("--password-stdin", StringComparison.OrdinalIgnoreCase))
                    passwordStdin = true;
                else if (a.Equals("--no-shortcuts", StringComparison.OrdinalIgnoreCase))
                    noShortcuts = true;
                else if (a.Equals("--no-launch", StringComparison.OrdinalIgnoreCase))
                    noLaunch = true;
                else if (a.Equals("--no-register", StringComparison.OrdinalIgnoreCase))
                    noRegister = true;
                else if ((a.Equals("--dir", StringComparison.OrdinalIgnoreCase) || a.Equals("/D", StringComparison.OrdinalIgnoreCase)) && i + 1 < args.Length)
                    dirArg = args[++i];
                else if (a.Equals("--wait-pid", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    int wp;
                    if (int.TryParse(args[++i], out wp) && wp > 0) waitPidArg = wp;
                }
                else if (a.Equals("--launch-args", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                    launchArgsArg = args[++i];
                else if (a.Equals("--status-file", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                    statusFileArg = args[++i];
            }

            if (selfTest)
            {
                string report;
                bool ok = InstallerCore.SelfTest(out report);
                try
                {
                    using (StreamWriter sw = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)))
                    {
                        sw.Write(report);
                        sw.Flush();
                    }
                }
                catch { }
                return ok ? 0 : 1;
            }

            if (silent)
            {
                StreamWriter stdoutWriter = null;
                List<string> silentLogs = new List<string>();
                string targetDirForStatus = string.IsNullOrWhiteSpace(dirArg) ? InstallOptions.DefaultInstallDir() : dirArg;
                try { stdoutWriter = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true }; } catch { }
                InstallOptions opts = null;
                try
                {
                    opts = new InstallOptions
                    {
                        InstallDir = targetDirForStatus,
                        CreateDesktopShortcut = !noShortcuts,
                        CreateStartMenuShortcut = !noShortcuts,
                        LaunchAfterInstall = !noLaunch,
                        RegisterUninstall = !noRegister,
                        WaitPid = waitPidArg,
                        LaunchArgs = launchArgsArg,
                        StatusFile = statusFileArg,
                        SilentLogs = silentLogs
                    };
                    if (passwordStdin)
                    {
                        using (StreamReader sr = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false)))
                        {
                            opts.PanelPassword = (sr.ReadToEnd() ?? "").TrimEnd('\r', '\n');
                        }
                    }
                    InstallerCore.RunInstall(
                        opts,
                        delegate (int pct, string msg)
                        {
                            string line = "[" + pct + "%] " + msg;
                            silentLogs.Add(line);
                            try { if (stdoutWriter != null) stdoutWriter.WriteLine(line); } catch { }
                        },
                        delegate (string line)
                        {
                            silentLogs.Add(line);
                            try { if (stdoutWriter != null) stdoutWriter.WriteLine(line); } catch { }
                        }
                    );
                    if (!opts.StatusWritten)
                        InstallerCore.WriteSilentStatus(statusFileArg, true, targetDirForStatus, "", false, silentLogs);
                    return 0;
                }
                catch (Exception ex)
                {
                    silentLogs.Add("Install failed: " + ex.Message);
                    if (opts == null || !opts.StatusWritten)
                        InstallerCore.WriteSilentStatus(statusFileArg, false, targetDirForStatus, ex.Message, opts != null && opts.DidRollback, silentLogs);
                    try
                    {
                        using (StreamWriter ew = new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)))
                        {
                            ew.WriteLine("Install failed: " + ex);
                            ew.Flush();
                        }
                    }
                    catch { }
                    return 1;
                }
                finally
                {
                    if (stdoutWriter != null) { try { stdoutWriter.Dispose(); } catch { } }
                }
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new SetupForm());
            return 0;
        }
    }
}

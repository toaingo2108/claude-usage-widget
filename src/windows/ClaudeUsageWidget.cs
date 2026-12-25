// Claude Usage Widget for Windows (WPF, .NET Framework 4.x - built into Windows 10/11).
// Shows plan usage limits for several accounts: Claude (via the Claude Code CLI login) and
// ChatGPT (Codex limits, via the Codex CLI login), plus local Claude Code token counts.
// Each account's login lives in its own config folder (CLAUDE_CONFIG_DIR / CODEX_HOME).
// Tokens are only sent to their own provider (api.anthropic.com / platform.claude.com,
// chatgpt.com / auth.openai.com). Expired access tokens are refreshed with the stored refresh
// token and written back to that account's own login file.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using IOPath = System.IO.Path;
using WPath = System.Windows.Shapes.Path;
using WEllipse = System.Windows.Shapes.Ellipse;
using Dict = System.Collections.Generic.Dictionary<string, object>;

[assembly: AssemblyTitle("Claude Usage Widget")]
[assembly: AssemblyProduct("Claude Usage Widget")]
[assembly: AssemblyDescription("Desktop widget showing Claude / ChatGPT plan usage limits")]
// AssemblyVersion / AssemblyFileVersion and AppInfo come from out\Version.g.cs (build.ps1, version.json)

namespace ClaudeUsageWidget
{
    class LimitWin { public string Label; public double Pct; public string ResetsAt; }
    class Official { public string Plan; public string Email; public string FetchedAt; public List<LimitWin> Windows = new List<LimitWin>();
        public int Resets; public List<string> ResetEnds = new List<string>(); }   // ChatGPT limit resets still unused
    class Rec { public string Id; public DateTime Time; public long Total; }
    class FileCache { public long Stamp; public List<Rec> Recs; }

    static class Paths
    {
        // CLAUDE_USAGE_WIDGET_HOME points the whole widget at a fake home folder (testing only).
        public static readonly string TestHome = Environment.GetEnvironmentVariable("CLAUDE_USAGE_WIDGET_HOME");
        public static bool TestMode { get { return !string.IsNullOrEmpty(TestHome); } }
        public static readonly string Home = TestMode ? TestHome : Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        public static readonly string DataDir = TestMode ? IOPath.Combine(TestHome, "widget-data")
            : IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ClaudeUsageWidget");
    }

    class Account
    {
        public string Id, Provider, Name, Dir;
        public Official Data;
        public string Error;
        public bool NeedLogin, LoginLaunched, Fetching;
        public long StampAtFail = -1, ProfileStamp = -1;

        public bool IsCodex { get { return Provider == "codex"; } }
        public string ProviderName { get { return IsCodex ? "ChatGPT" : "Claude"; } }
        public string Display { get { return string.IsNullOrEmpty(Name) ? ProviderName : Name; } }
        public string Email { get { return Data != null ? Data.Email : null; } }
        public string Color { get { return IsCodex ? "#FF10A37F" : "#FFD97757"; } }
        public string ConfigDir
        {
            get
            {
                if (!string.IsNullOrEmpty(Dir)) return Dir;
                string env = Paths.TestMode ? null : Environment.GetEnvironmentVariable(IsCodex ? "CODEX_HOME" : "CLAUDE_CONFIG_DIR");
                return !string.IsNullOrEmpty(env) ? env : IOPath.Combine(Paths.Home, IsCodex ? ".codex" : ".claude");
            }
        }
        public string CredPath { get { return IOPath.Combine(ConfigDir, IsCodex ? "auth.json" : ".credentials.json"); } }
    }

    // dark colours for the tray menu, matching the widget
    class DarkMenuColors : System.Windows.Forms.ProfessionalColorTable
    {
        static readonly System.Drawing.Color Bg = System.Drawing.Color.FromArgb(38, 38, 36);
        static readonly System.Drawing.Color Hover = System.Drawing.Color.FromArgb(62, 62, 60);
        static readonly System.Drawing.Color Line = System.Drawing.Color.FromArgb(70, 70, 68);
        public override System.Drawing.Color ToolStripDropDownBackground { get { return Bg; } }
        public override System.Drawing.Color MenuBorder { get { return Line; } }
        public override System.Drawing.Color MenuItemBorder { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelected { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelectedGradientBegin { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelectedGradientEnd { get { return Hover; } }
        public override System.Drawing.Color MenuItemPressedGradientBegin { get { return Hover; } }
        public override System.Drawing.Color MenuItemPressedGradientEnd { get { return Hover; } }
        public override System.Drawing.Color ImageMarginGradientBegin { get { return Bg; } }
        public override System.Drawing.Color ImageMarginGradientMiddle { get { return Bg; } }
        public override System.Drawing.Color ImageMarginGradientEnd { get { return Bg; } }
        public override System.Drawing.Color SeparatorDark { get { return Line; } }
        public override System.Drawing.Color SeparatorLight { get { return Bg; } }
    }

    static class Program
    {
        [STAThread]
        static void Main()
        {
            WidgetUpdate.Updater.Startup();   // after a self-update: wait for the old process, remove the .old exe
            bool created;
            string mutexName = @"Local\ClaudeUsageWidget" + (Paths.TestMode ? "-test" : "");
            string showName = mutexName + "-show";
            using (var m = new Mutex(true, mutexName, out created))
            {
                if (!created)
                {
                    // already running (maybe hidden in the tray): ask it to show its window
                    try { using (var ev = EventWaitHandle.OpenExisting(showName)) ev.Set(); } catch { }
                    return;
                }
                var app = new Application();
                app.ShutdownMode = ShutdownMode.OnMainWindowClose;
                var w = new Widget();
                var show = new EventWaitHandle(false, EventResetMode.AutoReset, showName);
                var th = new Thread(delegate ()
                {
                    while (show.WaitOne()) w.Win.Dispatcher.BeginInvoke(new Action(w.ShowWidget));
                }) { IsBackground = true };
                th.Start();
                app.Run(w.Win);
            }
        }
    }

    // ======================================================================================
    // Network + login files
    // ======================================================================================
    static class Api
    {
        const string ClaudeClientId = "9d1c250a-e61b-44d9-88ed-5944d1962f5e";   // Claude Code's public OAuth client
        const string CodexClientId = "app_EMoamEEZ73f0CkXaXp7hrann";            // Codex CLI's public OAuth client
        static readonly object RefreshLock = new object();
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly DateTime Epoch = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc);

        static JavaScriptSerializer Ser() { return new JavaScriptSerializer { MaxJsonLength = int.MaxValue }; }
        public static object Get(Dict d, string k) { object v; return d != null && d.TryGetValue(k, out v) ? v : null; }
        public static double ToDouble(object v) { try { return v == null ? 0 : Convert.ToDouble(v, Inv); } catch { return 0; } }
        static long NowMs() { return (long)(DateTime.UtcNow - Epoch).TotalMilliseconds; }
        static long NowSec() { return NowMs() / 1000; }

        public static long Stamp(string path)
        {
            try { return File.Exists(path) ? File.GetLastWriteTimeUtc(path).Ticks : 0; } catch { return 0; }
        }

        public static Dict ReadJson(string path)
        {
            try
            {
                if (!File.Exists(path)) return null;
                string text;
                using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                using (var sr = new StreamReader(fs, Encoding.UTF8))
                    text = sr.ReadToEnd();
                return Ser().Deserialize<Dict>(text);
            }
            catch { return null; }
        }

        static void WriteJsonAtomic(string path, Dict doc)
        {
            string tmp = path + ".widget-tmp";
            File.WriteAllText(tmp, Ser().Serialize(doc), new UTF8Encoding(false));
            try { File.Replace(tmp, path, null); }
            catch { File.Copy(tmp, path, true); try { File.Delete(tmp); } catch { } }
        }

        // Returns the HTTP status (0 = network error, body then holds the message).
        static int Http(string method, string url, string bearer, Dictionary<string, string> headers, string jsonBody, out string body)
        {
            ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
            var req = (HttpWebRequest)WebRequest.Create(url);
            req.Method = method; req.Timeout = 20000; req.Accept = "application/json"; req.UserAgent = "claude-usage-widget/1.1";
            if (bearer != null) req.Headers.Add("Authorization", "Bearer " + bearer);
            if (headers != null) foreach (var kv in headers) req.Headers.Add(kv.Key, kv.Value);
            try
            {
                if (jsonBody != null)
                {
                    var bytes = Encoding.UTF8.GetBytes(jsonBody);
                    req.ContentType = "application/json"; req.ContentLength = bytes.Length;
                    using (var s = req.GetRequestStream()) s.Write(bytes, 0, bytes.Length);
                }
                using (var resp = (HttpWebResponse)req.GetResponse())
                using (var sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
                {
                    body = sr.ReadToEnd();
                    return (int)resp.StatusCode;
                }
            }
            catch (WebException ex)
            {
                var hr = ex.Response as HttpWebResponse;
                if (hr == null) { body = ex.Message; return 0; }
                try { using (var sr = new StreamReader(hr.GetResponseStream(), Encoding.UTF8)) body = sr.ReadToEnd(); } catch { body = ""; }
                return (int)hr.StatusCode;
            }
        }

        // login file -> when the widget last refreshed it; a 401 right after our own refresh means "log in again"
        static readonly Dictionary<string, DateTime> LastRefresh = new Dictionary<string, DateTime>();
        static bool RecentlyRefreshed(string path)
        {
            lock (LastRefresh) { DateTime t; return LastRefresh.TryGetValue(path, out t) && (DateTime.UtcNow - t).TotalMinutes < 10; }
        }
        static void MarkRefreshed(string path) { lock (LastRefresh) LastRefresh[path] = DateTime.UtcNow; }

        // Folders the widget made for extra accounts; only these are ever deleted whole.
        public static bool IsWidgetAccountDir(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return false;
            try
            {
                string full = Path.GetFullPath(dir).TrimEnd('\\', '/');
                foreach (var root in new[] { ".claude-accounts", ".codex-accounts" })
                {
                    string r = Path.GetFullPath(Path.Combine(Paths.Home, root)).TrimEnd('\\', '/') + Path.DirectorySeparatorChar;
                    if (full.StartsWith(r, StringComparison.OrdinalIgnoreCase) && full.Length > r.Length) return true;
                }
            }
            catch { }
            return false;
        }

        // Logs the account out on this machine: deletes its login file (or the widget-made account folder).
        // Returns null on success, else the error.
        public static string DeleteLogin(Account a)
        {
            try
            {
                lock (RefreshLock)   // no token refresh can write the file back meanwhile
                {
                    if (IsWidgetAccountDir(a.Dir)) { if (Directory.Exists(a.Dir)) Directory.Delete(a.Dir, true); }
                    else if (File.Exists(a.CredPath)) File.Delete(a.CredPath);
                }
                return null;
            }
            catch (Exception e) { return e.Message; }
        }

        static void HttpError(int code, string body, out string err, out bool login)
        {
            login = false;
            if (code == 401) { err = "phiên đăng nhập không hợp lệ (401)"; login = true; }
            else if (code == 403) err = "bị từ chối (403)";
            else if (code == 429) err = "gọi quá nhiều lần (429), thử lại sau";
            else if (code == 0) err = body;
            else err = "HTTP " + code;
        }

        public static bool HasLogin(Account a)
        {
            var doc = ReadJson(a.CredPath);
            if (doc == null) return false;
            if (a.IsCodex)
            {
                var t = Get(doc, "tokens") as Dict;
                return t != null && !string.IsNullOrEmpty(Get(t, "access_token") as string);
            }
            var o = Get(doc, "claudeAiOauth") as Dict;
            return o != null && !string.IsNullOrEmpty(Get(o, "accessToken") as string);
        }

        static string Iso(DateTime utc) { return utc.ToString("yyyy-MM-ddTHH:mm:ssZ", Inv); }

        // ---------------- Claude ----------------
        static bool ReadClaude(string path, out string access, out long expMs)
        {
            access = null; expMs = 0;
            var o = Get(ReadJson(path), "claudeAiOauth") as Dict;
            if (o == null) return false;
            access = Get(o, "accessToken") as string;
            expMs = (long)ToDouble(Get(o, "expiresAt"));
            return !string.IsNullOrEmpty(access);
        }

        static bool RefreshClaude(string path, string usedAccess, out string err, out bool login)
        {
            err = null; login = false;
            lock (RefreshLock)
            {
                var doc = ReadJson(path);
                var o = Get(doc, "claudeAiOauth") as Dict;
                if (o == null) { err = "chưa đăng nhập"; login = true; return false; }
                string cur = Get(o, "accessToken") as string;
                if (cur != usedAccess && (long)ToDouble(Get(o, "expiresAt")) > NowMs() + 60000) return true;   // refreshed meanwhile
                string rt = Get(o, "refreshToken") as string;
                if (string.IsNullOrEmpty(rt)) { err = "phiên đăng nhập đã hết hạn"; login = true; return false; }

                var reqBody = new Dict { { "grant_type", "refresh_token" }, { "refresh_token", rt }, { "client_id", ClaudeClientId } };
                string body;
                int code = Http("POST", "https://platform.claude.com/v1/oauth/token", null, null, Ser().Serialize(reqBody), out body);
                if (code != 200)
                {
                    // Claude Code may have refreshed at the same moment (our refresh token is then already used)
                    string now2 = Get(Get(ReadJson(path), "claudeAiOauth") as Dict, "accessToken") as string;
                    if (!string.IsNullOrEmpty(now2) && now2 != usedAccess) return true;
                    if (code == 400 || code == 401) { err = "phiên đăng nhập đã hết hạn"; login = true; }
                    else err = "không làm mới được token (" + (code == 0 ? body : "HTTP " + code) + ")";
                    return false;
                }
                var r = Ser().Deserialize<Dict>(body);
                string at = Get(r, "access_token") as string;
                if (string.IsNullOrEmpty(at)) { err = "không làm mới được token"; return false; }
                o["accessToken"] = at;
                string nrt = Get(r, "refresh_token") as string;
                if (!string.IsNullOrEmpty(nrt)) o["refreshToken"] = nrt;
                double ei = ToDouble(Get(r, "expires_in"));
                o["expiresAt"] = NowMs() + (long)((ei > 0 ? ei : 3600) * 1000);
                WriteJsonAtomic(path, doc);
                MarkRefreshed(path);
                return true;
            }
        }

        public static Official FetchClaude(string path, bool wantProfile, out string err, out bool login)
        {
            err = null; login = false;
            string access; long exp;
            if (!ReadClaude(path, out access, out exp)) { err = "chưa đăng nhập"; login = true; return null; }
            bool refreshed = false;
            // Only refresh once the token has really expired, so an active Claude Code session refreshes it itself.
            if (exp > 0 && exp < NowMs() - 120000)
            {
                if (!RefreshClaude(path, access, out err, out login)) return null;
                ReadClaude(path, out access, out exp);
                refreshed = true;
            }
            var hdr = new Dictionary<string, string> { { "anthropic-beta", "oauth-2025-04-20" } };
            string body;
            int code = Http("GET", "https://api.anthropic.com/api/oauth/usage", access, hdr, null, out body);
            if (code == 401 && !refreshed && !RecentlyRefreshed(path))
            {
                if (!RefreshClaude(path, access, out err, out login)) return null;
                ReadClaude(path, out access, out exp);
                code = Http("GET", "https://api.anthropic.com/api/oauth/usage", access, hdr, null, out body);
            }
            if (code != 200) { HttpError(code, body, out err, out login); return null; }

            var res = ParseClaude(Ser().Deserialize<Dict>(body));
            if (res.Windows.Count == 0) { err = "phản hồi không có dữ liệu limit"; return null; }
            if (wantProfile)
            {
                string pb;
                if (Http("GET", "https://api.anthropic.com/api/oauth/profile", access, hdr, null, out pb) == 200)
                {
                    try { res.Email = Get(Get(Ser().Deserialize<Dict>(pb), "account") as Dict, "email") as string; } catch { }
                }
            }
            return res;
        }

        static Official ParseClaude(Dict j)
        {
            var tmp = new List<KeyValuePair<int, LimitWin>>();
            var lims = Get(j, "limits") as ArrayList;
            if (lims != null)
                foreach (object it in lims)
                {
                    var l = it as Dict;
                    if (l == null) continue;
                    string kind = (Get(l, "kind") as string) ?? "";
                    string group = Get(l, "group") as string;
                    string scopeName = null;
                    var sc = Get(l, "scope") as Dict;
                    if (sc != null)
                    {
                        var mdl = Get(sc, "model") as Dict;
                        if (mdl != null) scopeName = Get(mdl, "display_name") as string;
                        if (scopeName == null && Get(sc, "surface") != null) scopeName = Convert.ToString(Get(sc, "surface"), Inv);
                    }
                    string label;
                    if (kind == "weekly_all") label = "Weekly · all models";
                    else if (kind == "weekly_scoped") label = scopeName != null ? "Weekly · " + scopeName : "Weekly · scoped";
                    else if (kind.Contains("session") || kind.Contains("five_hour")) label = "Current session";
                    else label = kind.Replace('_', ' ') + (scopeName != null ? " · " + scopeName : "");
                    int order = group != "weekly" ? 0 : kind == "weekly_all" ? 1 : 2;
                    tmp.Add(new KeyValuePair<int, LimitWin>(order, new LimitWin { Label = label, Pct = ToDouble(Get(l, "percent")), ResetsAt = Get(l, "resets_at") as string }));
                }
            if (tmp.Count == 0 && j != null)   // fallback: older response shape
                foreach (var kv in j)
                {
                    var v = kv.Value as Dict;
                    if (v == null || Get(v, "utilization") == null) continue;
                    string k = kv.Key, label; int order;
                    if (k == "five_hour") { label = "Current session"; order = 0; }
                    else if (k == "seven_day") { label = "Weekly · all models"; order = 1; }
                    else if (k.StartsWith("seven_day_")) { label = "Weekly · " + Inv.TextInfo.ToTitleCase(k.Substring(10).Replace('_', ' ')); order = 2; }
                    else { label = k; order = 3; }
                    tmp.Add(new KeyValuePair<int, LimitWin>(order, new LimitWin { Label = label, Pct = Math.Round(ToDouble(Get(v, "utilization"))), ResetsAt = Get(v, "resets_at") as string }));
                }
            // The login file only has an internal tier code (e.g. "max") that does not always match the
            // plan name shown in Claude, so no plan name is shown for Claude.
            return new Official { Windows = tmp.OrderBy(x => x.Key).Select(x => x.Value).ToList(), FetchedAt = Iso(DateTime.UtcNow) };
        }

        // ---------------- ChatGPT (Codex) ----------------
        static Dict JwtPayload(string jwt)
        {
            try
            {
                string p = jwt.Split('.')[1].Replace('-', '+').Replace('_', '/');
                p = p.PadRight(p.Length + (4 - p.Length % 4) % 4, '=');
                return Ser().Deserialize<Dict>(Encoding.UTF8.GetString(Convert.FromBase64String(p)));
            }
            catch { return null; }
        }

        static bool ReadCodex(string path, out string access, out string accountId, out string idToken)
        {
            access = accountId = idToken = null;
            var t = Get(ReadJson(path), "tokens") as Dict;
            if (t == null) return false;
            access = Get(t, "access_token") as string;
            accountId = Get(t, "account_id") as string;
            idToken = Get(t, "id_token") as string;
            return !string.IsNullOrEmpty(access);
        }

        static bool RefreshCodex(string path, string usedAccess, out string err, out bool login)
        {
            err = null; login = false;
            lock (RefreshLock)
            {
                var doc = ReadJson(path);
                var t = Get(doc, "tokens") as Dict;
                if (t == null) { err = "chưa đăng nhập"; login = true; return false; }
                string cur = Get(t, "access_token") as string;
                if (cur != usedAccess && (long)ToDouble(Get(JwtPayload(cur), "exp")) > NowSec() + 60) return true;   // refreshed meanwhile
                string rt = Get(t, "refresh_token") as string;
                if (string.IsNullOrEmpty(rt)) { err = "phiên đăng nhập đã hết hạn"; login = true; return false; }

                var reqBody = new Dict { { "client_id", CodexClientId }, { "grant_type", "refresh_token" }, { "refresh_token", rt }, { "scope", "openid profile email" } };
                string body;
                int code = Http("POST", "https://auth.openai.com/oauth/token", null, null, Ser().Serialize(reqBody), out body);
                if (code != 200)
                {
                    // Codex may have refreshed at the same moment (our refresh token is then already used)
                    string now2 = Get(Get(ReadJson(path), "tokens") as Dict, "access_token") as string;
                    if (!string.IsNullOrEmpty(now2) && now2 != usedAccess) return true;
                    if (code == 400 || code == 401) { err = "phiên đăng nhập đã hết hạn"; login = true; }
                    else err = "không làm mới được token (" + (code == 0 ? body : "HTTP " + code) + ")";
                    return false;
                }
                var r = Ser().Deserialize<Dict>(body);
                string at = Get(r, "access_token") as string;
                if (string.IsNullOrEmpty(at)) { err = "không làm mới được token"; return false; }
                t["access_token"] = at;
                foreach (string k in new[] { "id_token", "refresh_token" })
                {
                    string v = Get(r, k) as string;
                    if (!string.IsNullOrEmpty(v)) t[k] = v;
                }
                doc["last_refresh"] = DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.ffffffZ", Inv);
                WriteJsonAtomic(path, doc);
                MarkRefreshed(path);
                return true;
            }
        }

        public static Official FetchCodex(string path, out string err, out bool login)
        {
            err = null; login = false;
            string access, accountId, idToken;
            if (!ReadCodex(path, out access, out accountId, out idToken)) { err = "chưa đăng nhập"; login = true; return null; }
            bool refreshed = false;
            long exp = (long)ToDouble(Get(JwtPayload(access), "exp"));
            if (exp > 0 && exp < NowSec() + 60)
            {
                if (!RefreshCodex(path, access, out err, out login)) return null;
                ReadCodex(path, out access, out accountId, out idToken);
                refreshed = true;
            }
            string body;
            int code = CodexUsage(access, accountId, idToken, out body);
            if (code == 401 && !refreshed && !RecentlyRefreshed(path))
            {
                if (!RefreshCodex(path, access, out err, out login)) return null;
                ReadCodex(path, out access, out accountId, out idToken);
                code = CodexUsage(access, accountId, idToken, out body);
            }
            if (code != 200) { HttpError(code, body, out err, out login); return null; }

            var j = Ser().Deserialize<Dict>(body);
            var res = ParseCodex(j);
            if (res.Windows.Count == 0) { err = "tài khoản không có limit Codex (gói Free?)"; return null; }
            string plan = Get(j, "plan_type") as string;
            if (!string.IsNullOrEmpty(plan)) res.Plan = Inv.TextInfo.ToTitleCase(plan.Replace('_', ' '));
            var idp = JwtPayload(idToken);
            res.Email = Get(idp, "email") as string;
            if (res.Email == null) res.Email = Get(Get(JwtPayload(access), "https://api.openai.com/profile") as Dict, "email") as string;
            res.Resets = (int)ToDouble(Get(Get(j, "rate_limit_reset_credits") as Dict, "available_count"));
            if (res.Resets > 0) res.ResetEnds = CodexResetEnds(path, res.Resets, access, accountId, idToken);
            return res;
        }

        static int CodexUsage(string access, string accountId, string idToken, out string body)
        {
            return CodexGet("usage", access, accountId, idToken, out body);
        }

        class ResetCache { public DateTime At; public int Count; public List<string> Ends; }
        static readonly Dictionary<string, ResetCache> CodexResets = new Dictionary<string, ResetCache>();

        // Expiry of each unused limit reset (read only, never spends one). Asked at most every 30 minutes
        // while the count stays the same; if ChatGPT refuses, the last answer is kept, else only the count shows.
        static List<string> CodexResetEnds(string path, int count, string access, string accountId, string idToken)
        {
            ResetCache c;
            lock (CodexResets) CodexResets.TryGetValue(path, out c);
            if (c != null && c.Count == count && (DateTime.UtcNow - c.At).TotalMinutes < 30) return c.Ends;
            var ends = c != null && c.Count == count ? c.Ends : new List<string>();
            try
            {
                string body;
                if (CodexGet("rate-limit-reset-credits", access, accountId, idToken, out body) == 200)
                    ends = ParseResetEnds(Ser().Deserialize<Dict>(body));
            }
            catch { }
            lock (CodexResets) CodexResets[path] = new ResetCache { At = DateTime.UtcNow, Count = count, Ends = ends };
            return ends;
        }

        static List<string> ParseResetEnds(Dict j)
        {
            var ends = new List<string>();
            var arr = Get(j, "credits") as ArrayList;
            if (arr != null)
                foreach (object it in arr)
                {
                    var c = it as Dict;
                    if (c == null) continue;
                    string status = Get(c, "status") as string;
                    if (status != null && status != "available") continue;
                    object raw = Get(c, "expires_at");
                    string text = raw as string;
                    DateTimeOffset t;
                    if (text != null) { if (DateTimeOffset.TryParse(text, Inv, DateTimeStyles.AssumeUniversal, out t)) ends.Add(Iso(t.UtcDateTime)); }
                    else if (raw != null && ToDouble(raw) > 0) ends.Add(Iso(Epoch.AddSeconds(ToDouble(raw))));
                }
            ends.Sort(StringComparer.Ordinal);
            return ends;
        }

        static int CodexGet(string what, string access, string accountId, string idToken, out string body)
        {
            if (string.IsNullOrEmpty(accountId))
                accountId = Get(Get(JwtPayload(idToken), "https://api.openai.com/auth") as Dict, "chatgpt_account_id") as string;
            var hdr = new Dictionary<string, string>();
            if (!string.IsNullOrEmpty(accountId)) hdr["ChatGPT-Account-Id"] = accountId;
            return Http("GET", "https://chatgpt.com/backend-api/wham/" + what, access, hdr, null, out body);
        }

        static Official ParseCodex(Dict j)
        {
            var list = new List<KeyValuePair<int, LimitWin>>();
            var rl = (Get(j, "rate_limit") as Dict) ?? (Get(j, "rate_limits") as Dict);
            AddCodexWin(list, Get(rl, "primary_window") as Dict ?? Get(rl, "primary") as Dict, null);
            AddCodexWin(list, Get(rl, "secondary_window") as Dict ?? Get(rl, "secondary") as Dict, null);
            var extra = Get(j, "additional_rate_limits") as ArrayList;
            if (extra != null)
                foreach (object it in extra)
                {
                    var e = it as Dict;
                    if (e == null) continue;
                    string name = (Get(e, "limit_name") as string) ?? (Get(e, "title") as string) ?? (Get(e, "id") as string) ?? "Extra";
                    var src = (Get(e, "rate_limit") as Dict) ?? e;
                    AddCodexWin(list, Get(src, "primary_window") as Dict, name);
                    AddCodexWin(list, Get(src, "secondary_window") as Dict, name);
                }
            return new Official { Windows = list.OrderBy(x => x.Key).Select(x => x.Value).ToList(), FetchedAt = Iso(DateTime.UtcNow) };
        }

        static void AddCodexWin(List<KeyValuePair<int, LimitWin>> list, Dict w, string name)
        {
            if (w == null || Get(w, "used_percent") == null) return;
            double secs = ToDouble(Get(w, "limit_window_seconds"));
            if (secs <= 0) secs = ToDouble(Get(w, "window_minutes")) * 60;
            bool weekly = secs >= 172800;
            string span = weekly ? "Weekly" : secs > 0 ? (secs / 3600).ToString("0.#", Inv) + "h" : "";
            string label;
            if (name == null) label = weekly ? "Weekly limit" : (span + " limit").Trim();
            else if (Regex.IsMatch(name, "week|hour|\\d+h", RegexOptions.IgnoreCase)) label = name;
            else label = name + " · " + (weekly ? "weekly" : span);
            double resetAt = ToDouble(Get(w, "reset_at"));
            if (resetAt <= 0) resetAt = ToDouble(Get(w, "resets_at"));
            if (resetAt <= 0 && Get(w, "reset_after_seconds") != null) resetAt = NowSec() + ToDouble(Get(w, "reset_after_seconds"));
            string reset = resetAt > 0 ? Iso(Epoch.AddSeconds(resetAt)) : null;
            int order = (name == null ? 0 : 2) + (weekly ? 1 : 0);
            list.Add(new KeyValuePair<int, LimitWin>(order, new LimitWin { Label = label, Pct = ToDouble(Get(w, "used_percent")), ResetsAt = reset }));
        }
    }

    // ======================================================================================
    // Widget window
    // ======================================================================================
    class Widget
    {
        const int RefreshSec = 60;
        const int FetchMin = 3;
        const double ExpandedWidth = 330;
        const double BarWidth = 296;
        const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string RunName = "ClaudeUsageWidget";
        const string AppName = "Claude Usage Widget";

        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly CultureInfo En = CultureInfo.GetCultureInfo("en-US");
        static readonly string SettingsFile = IOPath.Combine(Paths.DataDir, "settings.json");
        static readonly string LegacyOfficialFile = IOPath.Combine(Paths.DataDir, "official-usage.json");
        static readonly string ProjectsDir = IOPath.Combine(Paths.Home, @".claude\projects");
        static readonly string ExePath = Assembly.GetExecutingAssembly().Location;

        static readonly Regex RxId = new Regex("\"id\":\"(msg_[^\"]+)\"", RegexOptions.Compiled);
        static readonly Regex RxTs = new Regex("\"timestamp\":\"([^\"]+)\"", RegexOptions.Compiled);
        static readonly Regex[] RxNums = {
            new Regex("\"input_tokens\":(\\d+)", RegexOptions.Compiled),
            new Regex("\"output_tokens\":(\\d+)", RegexOptions.Compiled),
            new Regex("\"cache_creation_input_tokens\":(\\d+)", RegexOptions.Compiled),
            new Regex("\"cache_read_input_tokens\":(\\d+)", RegexOptions.Compiled) };

        const string Xaml = @"
<Window xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation'
        xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'
        Title='Claude Usage' Width='330' SizeToContent='Height'
        WindowStyle='None' AllowsTransparency='True' Background='Transparent'
        ShowInTaskbar='False' ResizeMode='NoResize' Topmost='True'>
  <Border x:Name='Card' CornerRadius='12' Background='#F0262624' BorderBrush='#30FFFFFF' BorderThickness='1' Padding='16,12,16,12'>
    <StackPanel>
      <DockPanel x:Name='HeaderRow' Margin='0,0,0,12'>
        <Border DockPanel.Dock='Right' x:Name='CloseBtn' Width='20' Height='20' CornerRadius='4' Margin='6,0,-6,0'
                Background='Transparent' Cursor='Hand' ToolTip='Ẩn widget (vẫn chạy ở khay hệ thống, góc phải thanh tác vụ)'>
          <TextBlock Text='&#x2715;' Foreground='#B3FFFFFF' FontSize='11' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='MinBtn' Width='20' Height='20' CornerRadius='4' Margin='4,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Thu nhỏ / mở rộng'>
          <TextBlock x:Name='MinIcon' Text='&#x2014;' Foreground='#B3FFFFFF' FontSize='11' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='ReloadBtn' Width='20' Height='20' CornerRadius='4' Margin='4,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Tải lại limit ngay'>
          <TextBlock x:Name='ReloadIcon' Text='&#x27F3;' Foreground='#B3FFFFFF' FontSize='13' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='SettingsBtn' Width='20' Height='20' CornerRadius='4' Margin='6,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Cài đặt: tài khoản đang theo dõi'>
          <TextBlock Text='&#x2699;' FontFamily='Segoe UI Symbol' Foreground='#B3FFFFFF' FontSize='13' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <StackPanel DockPanel.Dock='Right' x:Name='Rings' Orientation='Horizontal' Margin='10,0,4,0' Visibility='Collapsed'/>
        <TextBlock x:Name='Header' Text='Plan usage limits' Foreground='#A6FFFFFF' FontSize='12.5' VerticalAlignment='Center'/>
      </DockPanel>
      <StackPanel x:Name='Body'>
        <StackPanel x:Name='Accounts'/>
        <Border Height='1' Background='#20FFFFFF' Margin='0,10,0,8'/>
        <TextBlock Text='Token Claude Code trên máy này' Foreground='#80FFFFFF' FontSize='10'/>
        <TextBlock x:Name='Local' Foreground='#CCFFFFFF' FontSize='11' Margin='0,2,0,0'/>
      </StackPanel>
    </StackPanel>
  </Border>
</Window>";

        public Window Win;
        Border card, closeBtn, minBtn, reloadBtn, settingsBtn;
        DockPanel headerRow;
        TextBlock minIcon, reloadIcon, header, localText;
        StackPanel rings, body, accountsPanel;

        readonly JavaScriptSerializer js = new JavaScriptSerializer();
        readonly Dictionary<string, FileCache> fileCache = new Dictionary<string, FileCache>();
        readonly List<Account> accounts = new List<Account>();
        double setLeft = -1, setTop = -1;
        bool setTopmost = true, setCollapsed = false;
        double setScale = 1.0;
        static readonly double[] Scales = { 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75 };
        MenuItem miSize;
        string setRingLimit = "";   // limit shown by the collapsed rings for Claude accounts; "" = Weekly · all models
        int setColumns = 0;   // 0 = automatic (by number of accounts), else 1..4
        static readonly string[] LayoutNames = { "Tự động", "1 cột", "2 cột", "3 cột", "4 cột" };
        MenuItem miLayout;
        ComboBox settingsColsCombo;
        double gridWidth = ExpandedWidth;   // expanded widget width (unscaled) for the current columns
        const double CellGap = 16;          // between grid columns (unscaled)

        Window settingsWin;
        StackPanel settingsList;
        readonly Dictionary<Account, TextBlock> settingsStatus = new Dictionary<Account, TextBlock>();

        public Widget()
        {
            LoadSettings();
            foreach (var a in accounts) a.Data = LoadOfficial(a);

            Win = (Window)XamlReader.Parse(Xaml);
            card = (Border)Win.FindName("Card");
            headerRow = (DockPanel)Win.FindName("HeaderRow");
            closeBtn = (Border)Win.FindName("CloseBtn");
            minBtn = (Border)Win.FindName("MinBtn");
            reloadBtn = (Border)Win.FindName("ReloadBtn");
            settingsBtn = (Border)Win.FindName("SettingsBtn");
            minIcon = (TextBlock)Win.FindName("MinIcon");
            reloadIcon = (TextBlock)Win.FindName("ReloadIcon");
            header = (TextBlock)Win.FindName("Header");
            localText = (TextBlock)Win.FindName("Local");
            rings = (StackPanel)Win.FindName("Rings");
            body = (StackPanel)Win.FindName("Body");
            accountsPanel = (StackPanel)Win.FindName("Accounts");

            Win.Topmost = setTopmost;
            card.LayoutTransform = new ScaleTransform(setScale, setScale);
            PlaceWindow();

            Win.MouseLeftButtonDown += delegate
            {
                try { Win.DragMove(); } catch { }
                KeepOnScreen();
                setLeft = Win.Left; setTop = Win.Top; SaveSettings();
            };
            Win.SizeChanged += delegate { KeepOnScreen(); };
            Win.Loaded += delegate { KeepOnScreen(); };
            HookButton(closeBtn, "#40E5484D", delegate { Win.Hide(); });   // stays in the tray; tray menu "Thoát" quits
            HookButton(minBtn, "#30FFFFFF", delegate { setCollapsed = !setCollapsed; SaveSettings(); ApplyCollapsed(); });
            HookButton(reloadBtn, "#30FFFFFF", FetchAll);
            HookButton(settingsBtn, "#30FFFFFF", OpenSettings);
            updater = new WidgetUpdate.Updater(AppName, "ClaudeUsageWidget.exe", Paths.DataDir, Paths.TestMode, "CLAUDE_USAGE_WIDGET_UPDATE_FEED");
            updater.AttachUi(body, headerRow, () => body.Visibility != Visibility.Visible);
            updater.QuitApp = Quit;
            updater.Balloon = (title, text) => { if (tray == null) return; updateBalloon = true; tray.ShowBalloonTip(8000, title, text, System.Windows.Forms.ToolTipIcon.Info); };
            BuildMenu();
            BuildTray();
            Win.Closed += delegate { DisposeTray(); };
            updater.Start(Win.Dispatcher);
            if (WidgetUpdate.Updater.JustUpdated) updater.Balloon(AppName, "Đã cập nhật lên " + WidgetUpdate.Updater.Current);
            // accounts waiting for a login: check their login file every 3 s, fetch as soon as it changes
            var credTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(3) };
            credTimer.Tick += delegate
            {
                foreach (var a in accounts.ToList())
                {
                    if (!a.NeedLogin || a.Fetching) continue;
                    if (Api.Stamp(a.CredPath) != a.StampAtFail && Api.HasLogin(a)) StartFetch(a);
                }
            };
            credTimer.Start();

            var uiTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(RefreshSec) };
            uiTimer.Tick += delegate { UpdateUI(); };
            var fetchTimer = new DispatcherTimer { Interval = TimeSpan.FromMinutes(FetchMin) };
            fetchTimer.Tick += delegate { FetchAll(false); };
            Win.Loaded += delegate { UpdateUI(); FetchAll(); uiTimer.Start(); fetchTimer.Start(); };
        }

        // ---------- helpers ----------
        static Brush B(string hex)
        {
            var b = (SolidColorBrush)new BrushConverter().ConvertFrom(hex);
            b.Freeze();
            return b;
        }

        static object Get(Dict d, string k) { return Api.Get(d, k); }
        static double ToDouble(object v) { return Api.ToDouble(v); }

        static bool TryParseIso(string s, out DateTime local)
        {
            local = DateTime.MinValue;
            if (string.IsNullOrEmpty(s)) return false;
            DateTime d;
            if (!DateTime.TryParse(s, Inv, DateTimeStyles.AdjustToUniversal | DateTimeStyles.AssumeUniversal, out d)) return false;
            local = d.ToLocalTime();
            return true;
        }

        static string Fmt(long n)
        {
            if (n >= 1000000000) return (n / 1e9).ToString("0.##", Inv) + "B";
            if (n >= 1000000) return (n / 1e6).ToString("0.##", Inv) + "M";
            if (n >= 1000) return (n / 1e3).ToString("0.#", Inv) + "K";
            return n.ToString(Inv);
        }

        static string PctColor(double p) { return p >= 90 ? "#FFE5484D" : p >= 75 ? "#FFF2B84B" : "#FF4A8FE7"; }

        static TextBlock T(string text, string color, double size, bool bold = false)
        {
            return new TextBlock { Text = text ?? "", Foreground = B(color), FontSize = size, FontWeight = bold ? FontWeights.SemiBold : FontWeights.Normal, TextTrimming = TextTrimming.CharacterEllipsis };
        }

        static UIElement Dot(string color)
        {
            return new WEllipse { Width = 8, Height = 8, Fill = B(color), VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 1, 6, 0) };
        }

        void HookButton(Border b, string hover, Action action, string normal = "Transparent")
        {
            b.MouseEnter += delegate { b.Background = B(hover); };
            b.MouseLeave += delegate { b.Background = B(normal); };
            b.MouseLeftButtonDown += (s, e) => { e.Handled = true; action(); };
        }

        Border Btn(string text, string bg, string hover, Action act, double size = 12)
        {
            var b = new Border { Background = B(bg), CornerRadius = new CornerRadius(6), Padding = new Thickness(12, 6, 12, 6), Cursor = Cursors.Hand, HorizontalAlignment = HorizontalAlignment.Left };
            b.Child = new TextBlock { Text = text, Foreground = Brushes.White, FontSize = size, FontWeight = FontWeights.SemiBold };
            HookButton(b, hover, act, bg);
            return b;
        }

        Border SmallBtn(string text, Action act)
        {
            var b = new Border { Background = B("#26FFFFFF"), CornerRadius = new CornerRadius(5), Padding = new Thickness(9, 3, 9, 4), Cursor = Cursors.Hand, Margin = new Thickness(6, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center };
            b.Child = new TextBlock { Text = text, Foreground = Brushes.White, FontSize = 11 };
            HookButton(b, "#45FFFFFF", act, "#26FFFFFF");
            return b;
        }

        // ---------- settings ----------
        void LoadSettings()
        {
            Dict d = null;
            try { if (File.Exists(SettingsFile)) d = js.Deserialize<Dict>(File.ReadAllText(SettingsFile)); } catch { }
            if (d != null)
            {
                if (Get(d, "Left") != null) setLeft = ToDouble(Get(d, "Left"));
                if (Get(d, "Top") != null) setTop = ToDouble(Get(d, "Top"));
                if (Get(d, "Topmost") is bool) setTopmost = (bool)Get(d, "Topmost");
                if (Get(d, "Collapsed") is bool) setCollapsed = (bool)Get(d, "Collapsed");
                if (Get(d, "Scale") != null) setScale = Math.Max(0.5, Math.Min(2.5, ToDouble(Get(d, "Scale"))));
                if (Get(d, "RingLimit") is string) setRingLimit = (string)Get(d, "RingLimit");
                if (Get(d, "Columns") != null) setColumns = Math.Max(0, Math.Min(4, (int)ToDouble(Get(d, "Columns"))));
            }
            var list = Get(d, "Accounts") as ArrayList;
            if (list != null)
            {
                foreach (object it in list)
                {
                    var a = it as Dict;
                    if (a == null) continue;
                    string prov = Get(a, "Provider") as string;
                    if (prov != "claude" && prov != "codex") continue;
                    accounts.Add(new Account
                    {
                        Id = (Get(a, "Id") as string) ?? NewId(prov), Provider = prov,
                        Name = Get(a, "Name") as string, Dir = Get(a, "Dir") as string
                    });
                }
                return;
            }
            // first run / older version: the default Claude Code login, plus Codex if it is already logged in
            accounts.Add(new Account { Id = "claude-default", Provider = "claude" });
            var codex = new Account { Id = "codex-default", Provider = "codex" };
            if (File.Exists(codex.CredPath)) accounts.Add(codex);
        }

        static string NewId(string provider) { return provider + "-" + Guid.NewGuid().ToString("N").Substring(0, 8); }

        void SaveSettings()
        {
            try
            {
                Directory.CreateDirectory(Paths.DataDir);
                var accs = accounts.Select(a => (object)new Dict { { "Id", a.Id }, { "Provider", a.Provider }, { "Name", a.Name }, { "Dir", a.Dir } }).ToList();
                var d = new Dict { { "Left", setLeft }, { "Top", setTop }, { "Topmost", setTopmost }, { "Collapsed", setCollapsed }, { "Scale", setScale }, { "Columns", setColumns }, { "RingLimit", setRingLimit }, { "Accounts", accs } };
                File.WriteAllText(SettingsFile, js.Serialize(d), new UTF8Encoding(false));
            }
            catch { }
        }

        // keep the whole widget inside the work area of the monitor it is on (left/right/bottom too)
        void KeepOnScreen()
        {
            if (Win.ActualWidth <= 0) return;
            double sx = 1, sy = 1;
            var src = PresentationSource.FromVisual(Win);
            if (src != null && src.CompositionTarget != null) { sx = src.CompositionTarget.TransformToDevice.M11; sy = src.CompositionTarget.TransformToDevice.M22; }
            var center = new System.Drawing.Point((int)((Win.Left + Win.ActualWidth / 2) * sx), (int)((Win.Top + Win.ActualHeight / 2) * sy));
            var wa = System.Windows.Forms.Screen.FromPoint(center).WorkingArea;
            double l = wa.Left / sx, t = wa.Top / sy, r = wa.Right / sx, b = wa.Bottom / sy;
            double nl = Math.Max(l, Math.Min(Win.Left, r - Win.ActualWidth));
            double nt = Math.Max(t, Math.Min(Win.Top, b - Win.ActualHeight));
            if (Math.Abs(nl - Win.Left) > 0.5) Win.Left = nl;
            if (Math.Abs(nt - Win.Top) > 0.5) Win.Top = nt;
        }

        void PlaceWindow()
        {
            Win.WindowStartupLocation = WindowStartupLocation.Manual;
            var vs = new Rect(SystemParameters.VirtualScreenLeft, SystemParameters.VirtualScreenTop,
                              SystemParameters.VirtualScreenWidth, SystemParameters.VirtualScreenHeight);
            if (setLeft != -1 && vs.Contains(new Point(setLeft + 40, setTop + 10)))
            {
                Win.Left = setLeft; Win.Top = setTop;
            }
            else
            {
                var wa = SystemParameters.WorkArea;
                Win.Left = wa.Right - ExpandedWidth * setScale - 20; Win.Top = wa.Top + 20;
            }
        }

        // ---------- cached limits per account ----------
        static string OfficialPath(Account a) { return IOPath.Combine(Paths.DataDir, "official-" + a.Id + ".json"); }

        Official LoadOfficial(Account a)
        {
            try
            {
                string path = OfficialPath(a);
                if (!File.Exists(path) && a.Id == "claude-default") path = LegacyOfficialFile;
                if (!File.Exists(path)) return null;
                var j = js.Deserialize<Dict>(File.ReadAllText(path, Encoding.UTF8));
                var o = new Official { Plan = Get(j, "plan") as string, Email = Get(j, "email") as string, FetchedAt = Get(j, "fetchedAt") as string };
                var arr = Get(j, "windows") as ArrayList;
                if (arr != null)
                    foreach (object it in arr)
                    {
                        var w = it as Dict;
                        if (w == null) continue;
                        o.Windows.Add(new LimitWin { Label = Get(w, "label") as string, Pct = ToDouble(Get(w, "percentUsed")), ResetsAt = Get(w, "resetsAt") as string });
                    }
                o.Resets = (int)ToDouble(Get(j, "resets"));
                var ends = Get(j, "resetEnds") as ArrayList;
                if (ends != null) o.ResetEnds = ends.OfType<string>().ToList();
                if (a.IsCodex == false && a.Id == "claude-default" && path == LegacyOfficialFile) o.Plan = null;
                return o;
            }
            catch { return null; }
        }

        void SaveOfficial(Account a)
        {
            try
            {
                var o = a.Data;
                Directory.CreateDirectory(Paths.DataDir);
                var wins = o.Windows.Select(w => (object)new Dict { { "label", w.Label }, { "percentUsed", w.Pct }, { "resetsAt", w.ResetsAt } }).ToList();
                var d = new Dict { { "plan", o.Plan }, { "email", o.Email }, { "fetchedAt", o.FetchedAt }, { "windows", wins },
                    { "resets", o.Resets }, { "resetEnds", o.ResetEnds } };
                File.WriteAllText(OfficialPath(a), js.Serialize(d), new UTF8Encoding(false));
            }
            catch { }
        }

        // ---------- context menu ----------
        static bool IsAutostart()
        {
            try { using (var k = Registry.CurrentUser.OpenSubKey(RunKey)) return k != null && k.GetValue(RunName) != null; }
            catch { return false; }
        }

        static void SetAutostart(bool on)
        {
            using (var k = Registry.CurrentUser.CreateSubKey(RunKey))
            {
                if (on) k.SetValue(RunName, "\"" + ExePath + "\"");
                else k.DeleteValue(RunName, false);
            }
        }

        static void CreateDesktopShortcut()
        {
            try
            {
                Type t = Type.GetTypeFromProgID("WScript.Shell");
                dynamic sh = Activator.CreateInstance(t);
                string p = IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppName + ".lnk");
                dynamic lnk = sh.CreateShortcut(p);
                lnk.TargetPath = ExePath;
                lnk.WorkingDirectory = IOPath.GetDirectoryName(ExePath);
                lnk.IconLocation = ExePath + ",0";
                lnk.Description = AppName;
                lnk.Save();
                MessageBox.Show("Đã tạo shortcut \"" + AppName + "\" trên Desktop.", AppName);
            }
            catch (Exception ex) { MessageBox.Show("Không tạo được shortcut: " + ex.Message, AppName); }
        }

        void BuildMenu()
        {
            var menu = new ContextMenu();
            var miReload = new MenuItem { Header = "Tải lại limit ngay" };
            miReload.Click += delegate { FetchAll(); };
            var miSettings = new MenuItem { Header = "Cài đặt tài khoản…" };
            miSettings.Click += delegate { OpenSettings(); };
            var miTop = new MenuItem { Header = "Luôn nổi trên cùng", IsCheckable = true, IsChecked = setTopmost };
            miTop.Click += delegate { Win.Topmost = miTop.IsChecked; setTopmost = miTop.IsChecked; SaveSettings(); };
            var miAuto = new MenuItem { Header = "Tự chạy khi khởi động Windows", IsCheckable = true, IsChecked = IsAutostart() };
            miAuto.Click += delegate
            {
                try { SetAutostart(miAuto.IsChecked); }
                catch (Exception ex) { MessageBox.Show("Không đổi được: " + ex.Message, AppName); }
                miAuto.IsChecked = IsAutostart();
            };
            var miShortcut = new MenuItem { Header = "Tạo shortcut trên Desktop" };
            miShortcut.Click += delegate { CreateDesktopShortcut(); };
            var miExit = new MenuItem { Header = "Thoát" };
            miExit.Click += delegate { Quit(); };
            menu.Items.Add(miReload);
            menu.Items.Add(miSettings);
            miSize = new MenuItem { Header = "Kích thước hiển thị" };
            foreach (double s in Scales)
            {
                double sc = s;
                var mi = new MenuItem { Header = ScaleText(sc), IsCheckable = true, IsChecked = Math.Abs(sc - setScale) < 0.001 };
                mi.Click += delegate { SetScale(sc); };
                miSize.Items.Add(mi);
            }
            menu.Items.Add(miSize);
            miLayout = new MenuItem { Header = "Bố cục" };
            for (int i = 0; i < LayoutNames.Length; i++)
            {
                int v = i;
                var mi = new MenuItem { Header = LayoutNames[i], IsCheckable = true, IsChecked = v == setColumns };
                mi.Click += delegate { SetColumns(v); };
                miLayout.Items.Add(mi);
            }
            menu.Items.Add(miLayout);
            menu.Items.Add(miTop);
            menu.Items.Add(miAuto);
            menu.Items.Add(miShortcut);
            menu.Items.Add(new Separator());
            menu.Items.Add(miExit);
            updater.AddToWpfMenu(menu);
            Win.ContextMenu = menu;
        }

        // ---------- fetching ----------
        // Accounts waiting for a login are retried by the 3 s login-file check when that file changes,
        // so the timer does not keep refreshing a token the provider rejects. Manual reload fetches all.
        static string ScaleText(double s) { return Math.Round(s * 100).ToString(Inv) + "%" + (Math.Abs(s - 1) < 0.001 ? " (mặc định)" : ""); }

        void SetScale(double s)
        {
            if (Math.Abs(s - setScale) < 0.001) return;
            setScale = s;
            card.LayoutTransform = new ScaleTransform(s, s);
            if (miSize != null)
                for (int i = 0; i < miSize.Items.Count && i < Scales.Length; i++)
                    ((MenuItem)miSize.Items[i]).IsChecked = Math.Abs(Scales[i] - s) < 0.001;
            SaveSettings();
            UpdateUI();   // the number of columns that fit depends on the size
        }

        void SetColumns(int v)
        {
            v = Math.Max(0, Math.Min(4, v));
            if (miLayout != null)
                for (int i = 0; i < miLayout.Items.Count; i++) ((MenuItem)miLayout.Items[i]).IsChecked = i == v;
            if (settingsColsCombo != null && settingsColsCombo.SelectedIndex != v) settingsColsCombo.SelectedIndex = v;
            if (v == setColumns) return;
            setColumns = v;
            SaveSettings();
            UpdateUI();
        }

        // work area (in WPF units) of the monitor the widget is on
        Rect MonitorWorkArea()
        {
            try
            {
                double sx = 1, sy = 1;
                var src = PresentationSource.FromVisual(Win);
                if (src != null && src.CompositionTarget != null) { sx = src.CompositionTarget.TransformToDevice.M11; sy = src.CompositionTarget.TransformToDevice.M22; }
                double w = Win.ActualWidth > 0 ? Win.ActualWidth : ExpandedWidth * setScale;
                double h = Win.ActualHeight > 0 ? Win.ActualHeight : 100;
                var center = new System.Drawing.Point((int)((Win.Left + w / 2) * sx), (int)((Win.Top + h / 2) * sy));
                var wa = System.Windows.Forms.Screen.FromPoint(center).WorkingArea;
                return new Rect(wa.Left / sx, wa.Top / sy, wa.Width / sx, wa.Height / sy);
            }
            catch { return SystemParameters.WorkArea; }
        }

        // auto: 1 account -> 1 column, 2-4 -> 2, 5-9 -> 3, 10+ -> 4; never wider than 95 % of the monitor
        int GridColumns(Rect wa)
        {
            int n = accounts.Count;
            int c = setColumns > 0 ? setColumns : n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : 4;
            c = Math.Min(c, Math.Max(1, n));
            int max = (int)Math.Floor((wa.Width * 0.95 / setScale - ExpandedWidth) / (BarWidth + CellGap)) + 1;
            return Math.Max(1, Math.Min(c, max));
        }

        static Style thinScroll;
        static Style ThinScrollBar()
        {
            if (thinScroll == null)
                thinScroll = (Style)XamlReader.Parse(
@"<Style xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation' xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml' TargetType='ScrollBar'>
  <Setter Property='Width' Value='8'/>
  <Setter Property='MinWidth' Value='8'/>
  <Setter Property='Template'><Setter.Value>
    <ControlTemplate TargetType='ScrollBar'>
      <Track x:Name='PART_Track' IsDirectionReversed='True'>
        <Track.Thumb><Thumb><Thumb.Template><ControlTemplate TargetType='Thumb'>
          <Border CornerRadius='4' Background='#45FFFFFF' Margin='1,0,1,0'/>
        </ControlTemplate></Thumb.Template></Thumb></Track.Thumb>
      </Track>
    </ControlTemplate>
  </Setter.Value></Setter>
</Style>");
            return thinScroll;
        }

        void FetchAll() { FetchAll(true); }
        void FetchAll(bool manual) { foreach (var a in accounts.ToList()) if (manual || !a.NeedLogin) StartFetch(a); }

        void StartFetch(Account a)
        {
            if (a.Fetching) return;
            a.Fetching = true;
            UpdateUI();
            string path = a.CredPath;
            bool codex = a.IsCodex;
            bool wantProfile = string.IsNullOrEmpty(a.Email) || a.ProfileStamp != Api.Stamp(path);
            ThreadPool.QueueUserWorkItem(delegate
            {
                Official d = null; string err = null; bool login = false;
                try { d = codex ? Api.FetchCodex(path, out err, out login) : Api.FetchClaude(path, wantProfile, out err, out login); }
                catch (Exception ex) { err = ex.Message; }
                long stampAfter = Api.Stamp(path);
                Win.Dispatcher.BeginInvoke(new Action(delegate { OnFetched(a, d, err, login, stampAfter); }));
            });
        }

        void OnFetched(Account a, Official d, string err, bool login, long stampAfter)
        {
            a.Fetching = false;
            if (accounts.Contains(a))
            {
                a.Error = err;
                a.NeedLogin = d == null && login;
                if (a.NeedLogin) a.StampAtFail = stampAfter;
                else a.LoginLaunched = false;
                if (d != null)
                {
                    if (d.Email == null && a.Data != null) d.Email = a.Data.Email;
                    else if (d.Email != null) a.ProfileStamp = stampAfter;
                    a.Data = d;
                    SaveOfficial(a);
                }
            }
            UpdateUI();
            RefreshSettingsStatus();
        }

        // ---------- login windows ----------
        // Claude: installs Claude Code if needed, then "claude auth login" (with CLAUDE_CONFIG_DIR for extra accounts).
        const string ClaudeLoginScript = @"$Host.UI.RawUI.WindowTitle = 'Đăng nhập Claude - Claude Usage Widget'
$cfgDir = '__DIR__'
Write-Host '== Đăng nhập tài khoản Claude cho Claude Usage Widget ==' -ForegroundColor Cyan
$bin = Join-Path $env:USERPROFILE '.local\bin'
$claude = Join-Path $bin 'claude.exe'
if (-not (Test-Path $claude)) {
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { $claude = $cmd.Source }
}
if (-not (Test-Path $claude)) {
    Write-Host ''
    Write-Host 'Máy chưa có Claude Code CLI. Đang cài từ https://claude.ai/install.ps1 ...' -ForegroundColor Yellow
    try { Invoke-RestMethod https://claude.ai/install.ps1 | Invoke-Expression } catch { Write-Host $_ -ForegroundColor Red }
    $claude = Join-Path $bin 'claude.exe'
    if (-not (Test-Path $claude)) {
        Write-Host 'Cài Claude Code không thành công. Hãy thử lại hoặc cài thủ công: https://claude.ai/code' -ForegroundColor Red
        return
    }
}
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not (($userPath -split ';') -contains $bin)) {
    [Environment]::SetEnvironmentVariable('Path', (($userPath.TrimEnd(';') + ';' + $bin).TrimStart(';')), 'User')
    Write-Host 'Đã thêm Claude Code vào PATH.'
}
if ($cfgDir) {
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    $env:CLAUDE_CONFIG_DIR = $cfgDir
    Write-Host ''
    Write-Host ('Tài khoản này lưu đăng nhập riêng trong: ' + $cfgDir)
}
Write-Host ''
Write-Host 'Trình duyệt sẽ mở trang đăng nhập Claude:' -ForegroundColor Cyan
Write-Host '  1. Kiểm tra trình duyệt đang đăng nhập ĐÚNG tài khoản Claude muốn theo dõi'
Write-Host '     (nếu không, đăng xuất / chuyển tài khoản trên claude.ai rồi mở lại link)'
Write-Host '  2. Bấm Authorize'
Write-Host '  3. Khi widget hiện limit là xong - có thể đóng cửa sổ này'
Write-Host ''
& $claude auth login --claudeai
Write-Host ''
if ($LASTEXITCODE -eq 0) { Write-Host 'Đăng nhập xong. Có thể đóng cửa sổ này.' -ForegroundColor Green }
else { Write-Host 'Đăng nhập chưa thành công. Bấm lại nút đăng nhập trên widget để thử lại.' -ForegroundColor Red }
";

        // ChatGPT: installs the Codex CLI if needed, then "codex login" (with CODEX_HOME for extra accounts).
        const string CodexLoginScript = @"$Host.UI.RawUI.WindowTitle = 'Đăng nhập ChatGPT (Codex) - Claude Usage Widget'
$cfgDir = '__DIR__'
Write-Host '== Đăng nhập tài khoản ChatGPT (Codex CLI) cho Claude Usage Widget ==' -ForegroundColor Cyan
$codex = Join-Path $env:LOCALAPPDATA 'Programs\OpenAI\Codex\bin\codex.exe'
if (-not (Test-Path $codex)) {
    $cmd = Get-Command codex -ErrorAction SilentlyContinue
    if ($cmd) { $codex = $cmd.Source }
}
if (-not (Test-Path $codex)) {
    Write-Host ''
    Write-Host 'Máy chưa có Codex CLI. Đang cài từ https://chatgpt.com/codex/install.ps1 ...' -ForegroundColor Yellow
    $env:CODEX_NON_INTERACTIVE = '1'
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command 'Invoke-RestMethod https://chatgpt.com/codex/install.ps1 | Invoke-Expression'
    $codex = Join-Path $env:LOCALAPPDATA 'Programs\OpenAI\Codex\bin\codex.exe'
    if (-not (Test-Path $codex)) {
        Write-Host 'Cài Codex CLI không thành công. Hãy thử lại hoặc cài thủ công: https://developers.openai.com/codex/cli' -ForegroundColor Red
        return
    }
}
if ($cfgDir) {
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    $env:CODEX_HOME = $cfgDir
    Write-Host ''
    Write-Host ('Tài khoản này lưu đăng nhập riêng trong: ' + $cfgDir)
}
Write-Host ''
Write-Host 'Trình duyệt sẽ mở trang đăng nhập ChatGPT:' -ForegroundColor Cyan
Write-Host '  1. Đăng nhập ĐÚNG tài khoản ChatGPT muốn theo dõi (đăng xuất tài khoản khác nếu cần)'
Write-Host '  2. Khi widget hiện limit là xong - có thể đóng cửa sổ này'
Write-Host ''
& $codex login
Write-Host ''
if ($LASTEXITCODE -eq 0) { Write-Host 'Đăng nhập xong. Có thể đóng cửa sổ này.' -ForegroundColor Green }
else { Write-Host 'Đăng nhập chưa thành công. Bấm lại nút đăng nhập trên widget để thử lại.' -ForegroundColor Red }
";

        // A terminal that works as this account: CLAUDE_CONFIG_DIR / CODEX_HOME point at its login,
        // then claude / codex starts. The shell stays open afterwards with the same account.
        const string SessionScript = @"$Host.UI.RawUI.WindowTitle = '__TITLE__'
$cfgDir = '__DIR__'
$isCodex = '__CODEX__' -eq '1'
if ($isCodex) {
    $exe = Join-Path $env:LOCALAPPDATA 'Programs\OpenAI\Codex\bin\codex.exe'
    if (-not (Test-Path $exe)) { $c = Get-Command codex -ErrorAction SilentlyContinue; if ($c) { $exe = $c.Source } }
    if ($cfgDir) { $env:CODEX_HOME = $cfgDir } else { Remove-Item Env:CODEX_HOME -ErrorAction SilentlyContinue }
} else {
    $exe = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
    if (-not (Test-Path $exe)) { $c = Get-Command claude -ErrorAction SilentlyContinue; if ($c) { $exe = $c.Source } }
    if ($cfgDir) { $env:CLAUDE_CONFIG_DIR = $cfgDir } else { Remove-Item Env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue }
}
$name = if ($isCodex) { 'codex' } else { 'claude' }
Write-Host '== __TITLE__ ==' -ForegroundColor Cyan
if ($cfgDir) { Write-Host ('Đăng nhập của tài khoản này: ' + $cfgDir) -ForegroundColor DarkGray }
if (-not (Test-Path $exe)) {
    Write-Host ('Máy chưa có ' + $name + ' CLI. Bấm nút đăng nhập của tài khoản này trên widget để cài.') -ForegroundColor Yellow
    return
}
$dir = Split-Path $exe
if (-not (($env:Path -split ';') -contains $dir)) { $env:Path = $dir + ';' + $env:Path }
Write-Host ('Cửa sổ này dùng tài khoản trên. Gõ ' + $name + ' để mở lại sau khi thoát.') -ForegroundColor DarkGray
Write-Host ''
& $exe
";

        void OpenSession(Account a)
        {
            try
            {
                string title = a.ProviderName + " · " + (a.Email ?? a.Display) + " - Claude Usage Widget";
                string script = SessionScript.Replace("__TITLE__", title.Replace("'", "''"))
                    .Replace("__DIR__", (a.Dir ?? "").Replace("'", "''")).Replace("__CODEX__", a.IsCodex ? "1" : "0");
                string path = IOPath.Combine(IOPath.GetTempPath(), "claude-usage-widget-session-" + a.Id + ".ps1");
                File.WriteAllText(path, script, new UTF8Encoding(true));
                string home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
                string psArgs = "-NoProfile -ExecutionPolicy Bypass -NoExit -File \"" + path + "\"";
                // Windows Terminal when installed (tabs, better rendering), else a PowerShell window
                string wt = IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Microsoft\WindowsApps\wt.exe");
                var psi = File.Exists(wt)
                    ? new System.Diagnostics.ProcessStartInfo(wt, "-d \"" + home + "\" powershell.exe " + psArgs)
                    : new System.Diagnostics.ProcessStartInfo("powershell.exe", psArgs) { WorkingDirectory = home };
                psi.UseShellExecute = true;
                System.Diagnostics.Process.Start(psi);
            }
            catch (Exception ex) { MessageBox.Show("Không mở được terminal: " + ex.Message, AppName); }
        }

        void StartLogin(Account a)
        {
            try
            {
                string script = (a.IsCodex ? CodexLoginScript : ClaudeLoginScript).Replace("__DIR__", (a.Dir ?? "").Replace("'", "''"));
                string path = IOPath.Combine(IOPath.GetTempPath(), "claude-usage-widget-login-" + a.Id + ".ps1");
                File.WriteAllText(path, script, new UTF8Encoding(true));   // BOM: PowerShell 5.1 needs it for Vietnamese text
                System.Diagnostics.Process.Start("powershell.exe", "-NoProfile -ExecutionPolicy Bypass -NoExit -File \"" + path + "\"");
                a.NeedLogin = true;
                a.LoginLaunched = true;
                a.StampAtFail = Api.Stamp(a.CredPath);
                UpdateUI();
                RefreshSettingsStatus();
            }
            catch (Exception ex) { MessageBox.Show("Không mở được cửa sổ đăng nhập: " + ex.Message, AppName); }
        }

        // ---------- account management ----------
        void AddAccount(string provider)
        {
            string dir = null;
            if (accounts.Any(x => x.Provider == provider && string.IsNullOrEmpty(x.Dir)))
            {
                string root = IOPath.Combine(Paths.Home, provider == "codex" ? ".codex-accounts" : ".claude-accounts");
                int n = 2;
                while (Directory.Exists(IOPath.Combine(root, "account-" + n))) n++;
                dir = IOPath.Combine(root, "account-" + n);
                try { Directory.CreateDirectory(dir); } catch { }
            }
            var a = new Account { Id = NewId(provider), Provider = provider, Dir = dir };
            accounts.Add(a);
            SaveSettings();
            if (Api.HasLogin(a)) StartFetch(a);
            else StartLogin(a);
            UpdateUI();
            RebuildSettings();
        }

        void RemoveAccount(Account a)
        {
            string who = a.Display + (a.Email != null ? " (" + a.Email + ")" : "");
            if (MessageBox.Show(settingsWin ?? Win, "Bỏ theo dõi " + who + "?\n\nWidget chỉ ngừng hiển thị tài khoản này: không đăng xuất, không xoá file đăng nhập.",
                    AppName, MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes) return;
            accounts.Remove(a);
            try { File.Delete(OfficialPath(a)); } catch { }
            SaveSettings();
            UpdateUI();
            RebuildSettings();
        }

        void DeleteAccount(Account a)
        {
            string who = a.Display + (a.Email != null ? " (" + a.Email + ")" : "");
            bool wholeDir = Api.IsWidgetAccountDir(a.Dir);
            string what = wholeDir ? "Xoá thư mục đăng nhập:\n" + a.ConfigDir : "Xoá file đăng nhập:\n" + a.CredPath;
            string warn = a.Dir == null
                ? "\n\nĐây là đăng nhập mặc định của " + (a.IsCodex ? "Codex CLI" : "Claude Code") + " trên máy này: "
                  + (a.IsCodex ? "Codex" : "Claude Code") + " cũng sẽ bị đăng xuất."
                : "";
            if (MessageBox.Show(settingsWin ?? Win,
                    "Xoá tài khoản " + who + "?\n\n• Đăng xuất tài khoản này trên máy\n• Bỏ theo dõi trên widget\n• " + what + warn + "\n\nKhông hoàn tác được. Muốn dùng lại phải đăng nhập lại.",
                    AppName, MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes) return;
            string err = Api.DeleteLogin(a);
            if (err != null)
            {
                MessageBox.Show(settingsWin ?? Win, "Không xoá được file đăng nhập: " + err + "\n\nTài khoản vẫn được theo dõi.", AppName, MessageBoxButton.OK, MessageBoxImage.Error);
                return;
            }
            accounts.Remove(a);
            try { File.Delete(OfficialPath(a)); } catch { }
            SaveSettings();
            UpdateUI();
            RebuildSettings();
        }

        void MoveAccount(Account a, int delta)
        {
            int i = accounts.IndexOf(a), j = i + delta;
            if (i < 0 || j < 0 || j >= accounts.Count) return;
            accounts.RemoveAt(i);
            accounts.Insert(j, a);
            SaveSettings();
            UpdateUI();
            RebuildSettings();
        }
        string StatusText(Account a)
        {
            if (a.NeedLogin) return a.LoginLaunched ? "Đang chờ đăng nhập trong cửa sổ PowerShell…" : "Chưa đăng nhập" + (a.Error != null ? " (" + a.Error + ")" : "");
            if (a.Fetching && a.Email == null) return "Đang tải…";
            if (a.Error != null) return "Lỗi: " + a.Error + (a.Email != null ? " · " + a.Email : "");
            if (a.Email != null) return "Đã đăng nhập: " + a.Email + (a.Data != null && a.Data.Plan != null ? " · " + a.Data.Plan : "");
            return a.Data != null ? "Đã đăng nhập" : "Chưa có số liệu";
        }

        string StatusColor(Account a)
        {
            if (a.NeedLogin) return a.LoginLaunched ? "#FFF2B84B" : "#FFE5484D";
            if (a.Error != null) return "#FFE5484D";
            return "#CCFFFFFF";
        }

        // ---------- settings window ----------
        void OpenSettings()
        {
            if (settingsWin != null) { settingsWin.Activate(); return; }
            var w = new Window
            {
                Title = "Cài đặt tài khoản - " + AppName, Width = 470, SizeToContent = SizeToContent.Height, ResizeMode = ResizeMode.CanResizeWithGrip, MinWidth = 420, MaxHeight = SystemParameters.WorkArea.Height - 16,
                WindowStartupLocation = WindowStartupLocation.CenterScreen, Background = B("#FF262624"), Topmost = true
            };
            var dock = new DockPanel { Margin = new Thickness(18, 14, 18, 16), LastChildFill = true };
            var head = new StackPanel();
            var root = new StackPanel();
            head.Children.Add(T("Tài khoản đang theo dõi", "#FFFFFFFF", 15, true));
            var intro = T("Mỗi tài khoản lưu đăng nhập trong thư mục riêng. Widget tự làm mới phiên đăng nhập khi hết hạn.", "#80FFFFFF", 11);
            intro.TextWrapping = TextWrapping.Wrap; intro.Margin = new Thickness(0, 4, 0, 0);
            head.Children.Add(intro);

            settingsList = new StackPanel { Margin = new Thickness(0, 4, 0, 0) };
            var scroll = new ScrollViewer { Content = settingsList, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };

            var btns = new WrapPanel { Margin = new Thickness(0, 14, 0, 0) };
            var addC = Btn("+ Thêm tài khoản Claude", "#FFD97757", "#FFE08A6E", delegate { AddAccount("claude"); });
            addC.Margin = new Thickness(0, 0, 8, 0);
            btns.Children.Add(addC);
            btns.Children.Add(Btn("+ Thêm tài khoản ChatGPT", "#FF10A37F", "#FF1DBF95", delegate { AddAccount("codex"); }));
            root.Children.Add(btns);

            var note = T("ChatGPT: widget hiện limit Codex (5 giờ và tuần) của gói ChatGPT Plus/Pro/Business. OpenAI không cung cấp số tin nhắn chat còn lại trên chatgpt.com.", "#66FFFFFF", 10.5);
            note.TextWrapping = TextWrapping.Wrap; note.Margin = new Thickness(0, 10, 0, 0);
            root.Children.Add(note);

            var sizeRow = new DockPanel { Margin = new Thickness(0, 16, 0, 0) };
            var sizeLbl = T("Kích thước hiển thị của widget", "#FFFFFFFF", 12.5, true);
            sizeLbl.VerticalAlignment = VerticalAlignment.Center;
            var combo = new ComboBox { Width = 110, FontSize = 12 };
            foreach (double s in Scales) combo.Items.Add(ScaleText(s));
            int idx = Array.FindIndex(Scales, s => Math.Abs(s - setScale) < 0.001);
            if (idx < 0) { combo.Items.Add(ScaleText(setScale)); idx = combo.Items.Count - 1; }
            combo.SelectedIndex = idx;
            combo.SelectionChanged += delegate { if (combo.SelectedIndex >= 0 && combo.SelectedIndex < Scales.Length) SetScale(Scales[combo.SelectedIndex]); };
            DockPanel.SetDock(combo, Dock.Right);
            sizeRow.Children.Add(combo);
            sizeRow.Children.Add(sizeLbl);
            root.Children.Add(sizeRow);

            var colRow = new DockPanel { Margin = new Thickness(0, 10, 0, 0) };
            var colLbl = T("Bố cục (nhiều tài khoản xếp thành lưới ngang)", "#FFFFFFFF", 12.5, true);
            colLbl.VerticalAlignment = VerticalAlignment.Center;
            var cols = settingsColsCombo = new ComboBox { Width = 110, FontSize = 12 };
            foreach (var n in LayoutNames) cols.Items.Add(n);
            cols.SelectedIndex = setColumns;
            cols.SelectionChanged += delegate { if (cols.SelectedIndex >= 0) SetColumns(cols.SelectedIndex); };
            DockPanel.SetDock(cols, Dock.Right);
            colRow.Children.Add(cols);
            colRow.Children.Add(colLbl);
            root.Children.Add(colRow);

            var ringRow = new DockPanel { Margin = new Thickness(0, 10, 0, 0) };
            var ringLbl = T("Limit hiển thị khi thu gọn", "#FFFFFFFF", 12.5, true);
            ringLbl.VerticalAlignment = VerticalAlignment.Center;
            var ringChoices = RingChoices();
            var ring = new ComboBox { Width = 190, FontSize = 12, ToolTip = "Vòng tròn của mỗi tài khoản Claude khi widget thu gọn sẽ hiện limit này. Tài khoản ChatGPT luôn hiện limit cao nhất." };
            foreach (var kv in ringChoices) ring.Items.Add(kv.Value);
            ring.SelectedIndex = Math.Max(0, ringChoices.FindIndex(kv => kv.Key == setRingLimit));
            ring.SelectionChanged += delegate
            {
                if (ring.SelectedIndex < 0) return;
                setRingLimit = ringChoices[ring.SelectedIndex].Key;
                SaveSettings(); UpdateUI();
            };
            DockPanel.SetDock(ring, Dock.Right);
            ringRow.Children.Add(ring);
            ringRow.Children.Add(ringLbl);
            root.Children.Add(ringRow);

            var done = Btn("Xong", "#30FFFFFF", "#45FFFFFF", delegate { w.Close(); });
            done.HorizontalAlignment = HorizontalAlignment.Right; done.Margin = new Thickness(0, 14, 0, 0);
            root.Children.Add(done);

            // title on top, settings and buttons at the bottom, the list in between takes what is left
            // and scrolls: so the window can be resized by dragging (its edges or the grip)
            DockPanel.SetDock(head, Dock.Top); DockPanel.SetDock(root, Dock.Bottom);
            dock.Children.Add(head); dock.Children.Add(root); dock.Children.Add(scroll);
            w.Content = dock;
            // growing with the list (SizeToContent) must not push the bottom off the screen
            w.SizeChanged += delegate
            {
                var wa = SystemParameters.WorkArea;
                if (w.Top + w.ActualHeight > wa.Bottom) w.Top = Math.Max(wa.Top, wa.Bottom - w.ActualHeight);
            };            // smallest height: everything but the list, plus about two lines of it
            w.ContentRendered += delegate { w.MinHeight = Math.Min(w.ActualHeight, (w.ActualHeight - dock.ActualHeight) + dock.Margin.Top + dock.Margin.Bottom + head.ActualHeight + root.ActualHeight + 90); };            w.Closed += delegate { settingsWin = null; settingsList = null; settingsColsCombo = null; settingsStatus.Clear(); };
            settingsWin = w;
            RebuildSettings();
            w.Show();
        }

        void RebuildSettings()
        {
            if (settingsList == null) return;
            settingsList.Children.Clear();
            settingsStatus.Clear();
            if (accounts.Count == 0)
            {
                var empty = T("Chưa có tài khoản nào. Bấm nút bên dưới để thêm.", "#A6FFFFFF", 12);
                empty.Margin = new Thickness(0, 12, 0, 0);
                settingsList.Children.Add(empty);
            }
            foreach (var a in accounts) settingsList.Children.Add(AccountRow(a));
        }

        void RefreshSettingsStatus()
        {
            foreach (var kv in settingsStatus)
            {
                kv.Value.Text = StatusText(kv.Key);
                kv.Value.Foreground = B(StatusColor(kv.Key));
            }
        }

        UIElement AccountRow(Account a)
        {
            var cardB = new Border { Background = B("#14FFFFFF"), CornerRadius = new CornerRadius(8), Padding = new Thickness(12, 10, 12, 10), Margin = new Thickness(0, 10, 0, 0) };
            var sp = new StackPanel();

            var top = new DockPanel();
            var del = SmallBtn("Xoá tài khoản", delegate { DeleteAccount(a); });
            ((TextBlock)del.Child).Foreground = B("#FFFF8A8D");
            del.ToolTip = "Đăng xuất + bỏ theo dõi + xoá file đăng nhập";
            DockPanel.SetDock(del, Dock.Right); top.Children.Add(del);
            var rm = SmallBtn("Bỏ theo dõi", delegate { RemoveAccount(a); });
            rm.ToolTip = "Chỉ ngừng hiển thị, giữ nguyên đăng nhập";
            DockPanel.SetDock(rm, Dock.Right); top.Children.Add(rm);
            var lg = SmallBtn(Api.HasLogin(a) ? "Đăng nhập lại" : "Đăng nhập", delegate { StartLogin(a); });
            DockPanel.SetDock(lg, Dock.Right); top.Children.Add(lg);
            // change the order (widget, tray and this list follow it)
            int idx = accounts.IndexOf(a);
            var down = SmallBtn("▼", delegate { MoveAccount(a, 1); });
            down.ToolTip = "Chuyển xuống dưới"; down.Padding = new Thickness(7, 3, 7, 4);
            if (idx >= accounts.Count - 1) { down.IsEnabled = false; down.Opacity = 0.3; }
            DockPanel.SetDock(down, Dock.Right); top.Children.Add(down);
            var up = SmallBtn("▲", delegate { MoveAccount(a, -1); });
            up.ToolTip = "Chuyển lên trên"; up.Padding = new Thickness(7, 3, 7, 4);
            if (idx <= 0) { up.IsEnabled = false; up.Opacity = 0.3; }
            DockPanel.SetDock(up, Dock.Right); top.Children.Add(up);
            var title = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            title.Children.Add(Dot(a.Color));
            title.Children.Add(T(a.ProviderName, "#FFFFFFFF", 13, true));
            top.Children.Add(title);
            sp.Children.Add(top);

            var status = T(StatusText(a), StatusColor(a), 11.5);
            status.Margin = new Thickness(0, 6, 0, 0);
            status.TextWrapping = TextWrapping.Wrap;
            settingsStatus[a] = status;
            sp.Children.Add(status);

            var nameRow = new DockPanel { Margin = new Thickness(0, 8, 0, 0) };
            var lbl = T("Tên hiển thị", "#A6FFFFFF", 11.5);
            lbl.Width = 84; lbl.VerticalAlignment = VerticalAlignment.Center;
            nameRow.Children.Add(lbl);
            var tb = new TextBox
            {
                Text = a.Name ?? "", Background = B("#26FFFFFF"), Foreground = Brushes.White, CaretBrush = Brushes.White,
                BorderBrush = B("#40FFFFFF"), BorderThickness = new Thickness(1), Padding = new Thickness(6, 3, 6, 3), FontSize = 12,
                ToolTip = "Tuỳ chọn, ví dụ: Cá nhân, Công ty. Để trống thì hiện " + a.ProviderName + "."
            };
            tb.TextChanged += delegate { a.Name = tb.Text.Trim(); SaveSettings(); UpdateUI(); };
            nameRow.Children.Add(tb);
            sp.Children.Add(nameRow);

            var dir = T("Thư mục đăng nhập: " + a.ConfigDir, "#59FFFFFF", 10);
            dir.Margin = new Thickness(0, 6, 0, 0); dir.TextWrapping = TextWrapping.Wrap;
            sp.Children.Add(dir);

            cardB.Child = sp;
            return cardB;
        }

        // ---------- local Claude Code token counts ----------
        static List<Rec> ReadFile(string path)
        {
            var list = new List<Rec>();
            try
            {
                using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                using (var sr = new StreamReader(fs, Encoding.UTF8))
                {
                    string line;
                    while ((line = sr.ReadLine()) != null)
                    {
                        if (line.IndexOf("\"usage\"", StringComparison.Ordinal) < 0 || line.IndexOf("\"assistant\"", StringComparison.Ordinal) < 0) continue;
                        var mi = RxId.Match(line); var mt = RxTs.Match(line);
                        if (!mi.Success || !mt.Success) continue;
                        DateTime t;
                        if (!TryParseIso(mt.Groups[1].Value, out t)) continue;
                        long total = 0;
                        foreach (var rx in RxNums) { var m = rx.Match(line); if (m.Success) total += long.Parse(m.Groups[1].Value, Inv); }
                        list.Add(new Rec { Id = mi.Groups[1].Value, Time = t, Total = total });
                    }
                }
            }
            catch { }
            return list;
        }

        void LocalUsage(out long today, out long week)
        {
            today = 0; week = 0;
            var now = DateTime.Now; var since = now.AddDays(-7);
            var byId = new Dictionary<string, Rec>();
            try
            {
                if (Directory.Exists(ProjectsDir))
                    foreach (var f in new DirectoryInfo(ProjectsDir).GetFiles("*.jsonl", SearchOption.AllDirectories))
                    {
                        if (f.LastWriteTime < since) continue;
                        FileCache c;
                        if (!fileCache.TryGetValue(f.FullName, out c) || c.Stamp != f.LastWriteTime.Ticks)
                        {
                            c = new FileCache { Stamp = f.LastWriteTime.Ticks, Recs = ReadFile(f.FullName) };
                            fileCache[f.FullName] = c;
                        }
                        foreach (var r in c.Recs) if (r.Time >= since) byId[r.Id] = r;
                    }
            }
            catch { }
            foreach (var r in byId.Values) { week += r.Total; if (r.Time >= now.Date) today += r.Total; }
        }

        // ---------- UI ----------
        UIElement LimitRow(string label, double pct, string resetText)
        {
            var sp = new StackPanel { Margin = new Thickness(0, 0, 0, 12) };
            var dp = new DockPanel();
            var pctTb = new TextBlock { Text = pct.ToString("0", Inv) + "%", Foreground = B("#A6FFFFFF"), FontSize = 12, Margin = new Thickness(8, 0, 0, 0) };
            DockPanel.SetDock(pctTb, Dock.Right); dp.Children.Add(pctTb);
            var resetTb = new TextBlock { Text = resetText, Foreground = B("#80FFFFFF"), FontSize = 11, VerticalAlignment = VerticalAlignment.Center };
            DockPanel.SetDock(resetTb, Dock.Right); dp.Children.Add(resetTb);
            dp.Children.Add(new TextBlock { Text = label ?? "", Foreground = Brushes.White, FontSize = 12.5, FontWeight = FontWeights.SemiBold, TextTrimming = TextTrimming.CharacterEllipsis });
            sp.Children.Add(dp);

            var g = new Grid { Height = 4, Margin = new Thickness(0, 7, 0, 0) };
            g.Children.Add(new Border { Background = B("#33FFFFFF"), CornerRadius = new CornerRadius(2) });
            g.Children.Add(new Border
            {
                Background = B(PctColor(pct)), CornerRadius = new CornerRadius(2), HorizontalAlignment = HorizontalAlignment.Left,
                Width = Math.Max(0, Math.Min(100, pct)) / 100 * BarWidth
            });
            sp.Children.Add(g);
            return sp;
        }

        UIElement Ring(double pct, bool hasData, string shortLabel, string labelColor, string tip)
        {
            double size = 26, st = 3, r = (size - st) / 2, c = size / 2;
            var g = new Grid { Width = size, Height = size };
            g.Children.Add(new WEllipse { Width = size - st, Height = size - st, Stroke = B("#33FFFFFF"), StrokeThickness = st });
            double p = Math.Max(0, Math.Min(100, pct));
            var color = B(PctColor(pct));
            if (hasData && p >= 99.9)
                g.Children.Add(new WEllipse { Width = size - st, Height = size - st, Stroke = color, StrokeThickness = st });
            else if (hasData && p > 0)
            {
                double a = p / 100 * 2 * Math.PI;
                var fig = new PathFigure { StartPoint = new Point(c, c - r) };
                fig.Segments.Add(new ArcSegment(new Point(c + r * Math.Sin(a), c - r * Math.Cos(a)), new Size(r, r), 0, p > 50, SweepDirection.Clockwise, true));
                var geo = new PathGeometry(); geo.Figures.Add(fig);
                g.Children.Add(new WPath { Data = geo, Stroke = color, StrokeThickness = st, StrokeStartLineCap = PenLineCap.Round, StrokeEndLineCap = PenLineCap.Round });
            }
            g.Children.Add(new TextBlock { Text = hasData ? pct.ToString("0", Inv) : "–", Foreground = Brushes.White, FontSize = 9, FontWeight = FontWeights.SemiBold, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center });

            var sp = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 8, 0), ToolTip = tip, Background = Brushes.Transparent };
            sp.Children.Add(g);
            sp.Children.Add(new TextBlock { Text = shortLabel, Foreground = B(labelColor), FontSize = 11, Margin = new Thickness(5, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center });
            return sp;
        }

        // Percent and reset text of a window, accounting for resets that already happened.
        const string WeeklyAll = "Weekly · all models", RingMax = "max";

        // Claude: the limit picked in the settings; if this account has no such limit, Weekly · all models,
        // else the highest. ChatGPT: always its highest limit.
        double RingValue(Account a, DateTime now)
        {
            string want = a.IsCodex ? RingMax : (string.IsNullOrEmpty(setRingLimit) ? WeeklyAll : setRingLimit);
            double max = 0, chosen = -1, all = -1;
            foreach (var w in a.Data.Windows)
            {
                string rt;
                double p = EffectivePct(w, now, out rt);
                max = Math.Max(max, p);
                if (w.Label == want) chosen = p;
                if (w.Label == WeeklyAll) all = p;
            }
            return chosen >= 0 ? chosen : all >= 0 && want != RingMax ? all : max;
        }

        // choices for the collapsed rings: fixed ones plus every limit name seen on a Claude account
        List<KeyValuePair<string, string>> RingChoices()
        {
            var r = new List<KeyValuePair<string, string>> {
                new KeyValuePair<string, string>("", "Weekly · all models (mặc định)"),
                new KeyValuePair<string, string>("Current session", "Current session") };
            foreach (var a in accounts)
                if (!a.IsCodex && a.Data != null)
                    foreach (var w in a.Data.Windows)
                        if (w.Label != WeeklyAll && !r.Any(x => x.Key == w.Label)) r.Add(new KeyValuePair<string, string>(w.Label, w.Label));
            if (setRingLimit != "" && setRingLimit != RingMax && !r.Any(x => x.Key == setRingLimit))
                r.Add(new KeyValuePair<string, string>(setRingLimit, setRingLimit));
            r.Add(new KeyValuePair<string, string>(RingMax, "Cao nhất trong các limit"));
            return r;
        }

        static double EffectivePct(LimitWin w, DateTime now, out string resetText)
        {
            resetText = "";
            DateTime reset;
            if (!TryParseIso(w.ResetsAt, out reset)) return w.Pct;
            reset = reset.AddSeconds(30);   // round to nearest minute
            if (now >= reset) { resetText = "Đã reset"; return 0; }
            resetText = "Resets " + reset.ToString("MMM d, h:mm tt", En);
            return w.Pct;
        }

        const string CodexUsagePage = "https://chatgpt.com/codex/settings/usage";

        // "↻ 2 lượt reset · hết hạn 17/01 14:59, …" ('' when there is none); resets past their expiry drop out.
        static string ResetText(Official d, DateTime now, out bool soon)
        {
            soon = false;
            if (d == null || d.Resets <= 0) return "";
            var ends = new List<DateTime>();
            int gone = 0;
            foreach (var s in d.ResetEnds)
            {
                DateTime t;
                if (!TryParseIso(s, out t)) continue;
                if (t <= now) gone++; else ends.Add(t);
            }
            int count = d.Resets - gone;
            if (count <= 0) return "";
            string text = "↻ " + count + " lượt reset";
            if (ends.Count > 0)
            {
                soon = (ends[0] - now).TotalDays < 3;
                text += " · hết hạn " + string.Join(", ", ends.Take(3).Select(t => t.ToString("dd/MM HH:mm", Inv)).ToArray());
                if (ends.Count > 3) text += ", …";
            }
            return text;
        }

        UIElement AccountSection(Account a, DateTime now)
        {
            var sp = new StackPanel();

            var head = new DockPanel { Margin = new Thickness(0, 0, 0, 9) };
            string emailText = a.Email ?? (a.NeedLogin ? "chưa đăng nhập" : "");
            var email = T(emailText, "#80FFFFFF", 10.5);
            email.MaxWidth = 185; email.VerticalAlignment = VerticalAlignment.Center; email.Margin = new Thickness(8, 0, 0, 0);
            email.ToolTip = a.Email;
            {
                // ">_" opens a terminal running claude / codex as this account
                var term = new Border
                {
                    Width = 22, Height = 18, CornerRadius = new CornerRadius(4), Margin = new Thickness(6, 0, 0, 0),
                    Background = Brushes.Transparent, Cursor = Cursors.Hand, VerticalAlignment = VerticalAlignment.Center,
                    ToolTip = "Mở terminal " + (a.IsCodex ? "Codex" : "Claude Code") + " bằng tài khoản này",
                    Child = new TextBlock
                    {
                        Text = ">_", FontFamily = new FontFamily("Consolas"), FontSize = 11, FontWeight = FontWeights.Bold,
                        Foreground = B("#A6FFFFFF"), HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center
                    }
                };
                HookButton(term, "#30FFFFFF", delegate { OpenSession(a); });
                DockPanel.SetDock(term, Dock.Right); head.Children.Add(term);
            }
            DockPanel.SetDock(email, Dock.Right); head.Children.Add(email);
            var title = new StackPanel { Orientation = Orientation.Horizontal };
            title.Children.Add(Dot(a.Color));
            title.Children.Add(T(a.Display, "#FFFFFFFF", 12, true));
            string sub = (string.IsNullOrEmpty(a.Name) ? "" : a.ProviderName + " ") + (a.Data != null && a.Data.Plan != null ? a.Data.Plan : "");
            if (sub.Trim().Length > 0)
            {
                var subTb = T(sub.Trim(), "#80FFFFFF", 11);
                subTb.Margin = new Thickness(6, 0, 0, 0); subTb.VerticalAlignment = VerticalAlignment.Center;
                title.Children.Add(subTb);
            }
            head.Children.Add(title);
            sp.Children.Add(head);

            if (a.Data != null)
                foreach (var w in a.Data.Windows)
                {
                    string rt;
                    double pct = EffectivePct(w, now, out rt);
                    sp.Children.Add(LimitRow(w.Label, pct, rt));
                }

            bool soon;
            string resets = ResetText(a.Data, now, out soon);
            if (resets.Length > 0)
            {
                var rs = new TextBlock
                {
                    Text = resets, FontSize = 11, TextWrapping = TextWrapping.Wrap, Cursor = Cursors.Hand,
                    Foreground = B(soon ? "#FFF2B84B" : "#FF6FD3B4"), Margin = new Thickness(0, -4, 0, 8),
                    ToolTip = "Mở trang Usage của ChatGPT (widget không tự dùng lượt nào)", Background = Brushes.Transparent
                };
                rs.MouseLeftButtonDown += (s, e) => { e.Handled = true; try { System.Diagnostics.Process.Start(CodexUsagePage); } catch { } };
                sp.Children.Add(rs);
            }

            var st = new TextBlock { FontSize = 10, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, a.Data != null && a.Data.Windows.Count > 0 && resets.Length == 0 ? -4 : 0, 0, 0) };
            DateTime f;
            if (a.Fetching) { st.Text = "Đang tải limit…"; st.Foreground = B("#66FFFFFF"); }
            else if (a.NeedLogin && a.LoginLaunched) { st.Text = "Đang chờ bạn đăng nhập trong cửa sổ PowerShell… widget sẽ tự cập nhật."; st.Foreground = B("#FFF2B84B"); }
            else if (a.Error != null) { st.Text = "Lỗi tải limit: " + a.Error; st.Foreground = B("#FFE5484D"); }
            else if (a.Data != null && TryParseIso(a.Data.FetchedAt, out f))
            {
                var age = now - f;
                string ageText = age.TotalMinutes < 1 ? "vừa xong"
                    : age.TotalHours < 1 ? (int)age.TotalMinutes + " phút trước"
                    : age.TotalDays < 1 ? (int)age.TotalHours + " giờ trước"
                    : (int)age.TotalDays + " ngày trước";
                st.Text = "Cập nhật " + ageText + " (" + f.ToString("HH:mm dd/MM", Inv) + ")";
                st.Foreground = B(age.TotalMinutes >= 15 ? "#FFF2B84B" : "#66FFFFFF");
            }
            else { st.Text = "Chưa có số liệu"; st.Foreground = B("#66FFFFFF"); }
            sp.Children.Add(st);

            if (a.NeedLogin)
            {
                string text = a.LoginLaunched ? "Mở lại cửa sổ đăng nhập" : a.IsCodex ? "Đăng nhập ChatGPT" : "Đăng nhập Claude";
                var lb = a.IsCodex ? Btn(text, "#FF10A37F", "#FF1DBF95", delegate { StartLogin(a); }) : Btn(text, "#FFD97757", "#FFE08A6E", delegate { StartLogin(a); });
                lb.Margin = new Thickness(0, 8, 0, 0);
                sp.Children.Add(lb);
            }
            return sp;
        }

        void UpdateUI()
        {
            var now = DateTime.Now;
            reloadIcon.Opacity = accounts.Any(x => x.Fetching) ? 0.35 : 1;
            accountsPanel.Children.Clear();
            if (accounts.Count == 0)
            {
                var t = T("Chưa theo dõi tài khoản nào.", "#A6FFFFFF", 12);
                accountsPanel.Children.Add(t);
                var row = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 8, 0, 0) };
                var addC = Btn("+ Claude", "#FFD97757", "#FFE08A6E", delegate { AddAccount("claude"); });
                addC.Margin = new Thickness(0, 0, 8, 0);
                row.Children.Add(addC);
                row.Children.Add(Btn("+ ChatGPT", "#FF10A37F", "#FF1DBF95", delegate { AddAccount("codex"); }));
                accountsPanel.Children.Add(row);
            }
            // accounts in a grid: row by row, left to right, cards top-aligned
            var wa = MonitorWorkArea();
            int cols = GridColumns(wa);
            gridWidth = ExpandedWidth + (cols - 1) * (BarWidth + CellGap);
            var grid = new StackPanel();
            for (int i = 0; i < accounts.Count; i += cols)
            {
                if (i > 0) grid.Children.Add(new Border { Height = 1, Background = B("#20FFFFFF"), Margin = new Thickness(0, 12, 0, 12) });
                var row = new StackPanel { Orientation = Orientation.Horizontal };
                for (int j = i; j < Math.Min(i + cols, accounts.Count); j++)
                    row.Children.Add(new Border { Width = BarWidth, VerticalAlignment = VerticalAlignment.Top, Margin = new Thickness(j > i ? CellGap : 0, 0, 0, 0), Child = AccountSection(accounts[j], now) });
                grid.Children.Add(row);
            }
            if (accounts.Count > 0)
            {
                // taller than ~88 % of the screen: the accounts scroll (header and token line stay)
                double maxH = Math.Max(200, wa.Height * 0.88 / setScale - 110);
                grid.Measure(new Size(gridWidth - 34, double.PositiveInfinity));
                if (grid.DesiredSize.Height > maxH)
                {
                    var sv = new ScrollViewer { Content = grid, MaxHeight = maxH, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, Margin = new Thickness(0, 0, -12, 0) };
                    sv.Resources.Add(typeof(System.Windows.Controls.Primitives.ScrollBar), ThinScrollBar());
                    accountsPanel.Children.Add(sv);
                }
                else accountsPanel.Children.Add(grid);
            }

            long today, week;
            LocalUsage(out today, out week);
            localText.Text = "Hôm nay " + Fmt(today) + " · 7 ngày " + Fmt(week);
            ApplyCollapsed();
            UpdateTray();
        }

        // ---------- system tray (notification area) ----------
        System.Windows.Forms.NotifyIcon tray;
        System.Windows.Forms.ToolStripMenuItem tmShow;
        IntPtr trayHandle = IntPtr.Zero;
        string trayKey;

        [System.Runtime.InteropServices.DllImport("user32.dll")]
        static extern bool DestroyIcon(IntPtr handle);

        public void ShowWidget()
        {
            Win.Show();
            if (Win.WindowState == WindowState.Minimized) Win.WindowState = WindowState.Normal;
            Win.Activate();
            Win.Topmost = true;          // bring it to the front even when "always on top" is off
            Win.Topmost = setTopmost;
        }

        void Quit()
        {
            DisposeTray();
            Win.Close();
        }

        void DisposeTray()
        {
            if (tray == null) return;
            tray.Visible = false;
            tray.Dispose();
            tray = null;
            if (trayHandle != IntPtr.Zero) { DestroyIcon(trayHandle); trayHandle = IntPtr.Zero; }
        }

        void BuildTray()
        {
            var m = new System.Windows.Forms.ContextMenuStrip
            {
                Renderer = new System.Windows.Forms.ToolStripProfessionalRenderer(new DarkMenuColors()),
                ShowImageMargin = false, BackColor = System.Drawing.Color.FromArgb(38, 38, 36),
                ForeColor = System.Drawing.Color.White, Font = new System.Drawing.Font("Segoe UI", 9.5f)
            };
            tmShow = new System.Windows.Forms.ToolStripMenuItem("Ẩn widget");
            tmShow.Font = new System.Drawing.Font(m.Font, System.Drawing.FontStyle.Bold);
            tmShow.Click += delegate { if (Win.IsVisible) Win.Hide(); else ShowWidget(); };
            m.Items.Add(tmShow);
            m.Items.Add(new System.Windows.Forms.ToolStripSeparator());
            m.Items.Add("Tải lại limit ngay", null, delegate { FetchAll(); });
            m.Items.Add("Cài đặt tài khoản…", null, delegate { OpenSettings(); });
            m.Items.Add(new System.Windows.Forms.ToolStripSeparator());
            m.Items.Add("Thoát", null, delegate { Quit(); });
            updater.AddToTrayMenu(m);
            foreach (System.Windows.Forms.ToolStripItem it in m.Items) { it.ForeColor = System.Drawing.Color.White; it.Padding = new System.Windows.Forms.Padding(4, 3, 12, 3); }
            m.Opening += delegate { tmShow.Text = Win.IsVisible ? "Ẩn widget" : "Hiện widget"; };

            tray = new System.Windows.Forms.NotifyIcon { ContextMenuStrip = m, Text = AppName };
            // left click opens the same menu (right click does it by itself)
            tray.MouseUp += (s, e) =>
            {
                if (e.Button != System.Windows.Forms.MouseButtons.Left) return;
                var mi = typeof(System.Windows.Forms.NotifyIcon).GetMethod("ShowContextMenu", BindingFlags.Instance | BindingFlags.NonPublic);
                if (mi != null) mi.Invoke(tray, null);
            };
            tray.BalloonTipClicked += delegate { if (updateBalloon) updater.ShowDialog(); else ShowWidget(); };
            UpdateTray();
            tray.Visible = true;
        }

        // the tray icon is the collapsed-mode ring of the first account that has numbers
        void UpdateTray()
        {
            if (tray == null) return;
            var now = DateTime.Now;
            double value = 0; bool any = false;
            var tip = new StringBuilder("Claude Usage");
            foreach (var a in accounts)
            {
                bool has = a.Data != null && a.Data.Windows.Count > 0;
                double v = has ? RingValue(a, now) : 0;

                if (has && !any) { value = v; any = true; }
                tip.Append("\n" + ShortName(a) + ": " + (has ? v.ToString("0", Inv) + "%" : "–"));
            }
            string text = tip.ToString();
            if (text.Length > 63) text = text.Substring(0, 62) + "…";   // NotifyIcon limit
            tray.Text = text;

            int size = Math.Max(16, System.Windows.Forms.SystemInformation.SmallIconSize.Width);
            string key = size + "|" + (any ? Math.Round(value).ToString(Inv) : "-");
            if (key == trayKey) return;
            trayKey = key;
            using (var bmp = new System.Drawing.Bitmap(size, size))
            {
                using (var g = System.Drawing.Graphics.FromImage(bmp))
                {
                    g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                    g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAliasGridFit;
                    g.Clear(System.Drawing.Color.Transparent);
                    float pw = Math.Max(1.6f, size * 0.13f), r = (size - pw) / 2f - 0.5f, c = size / 2f;
                    using (var bg = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(240, 38, 38, 36)))
                        g.FillEllipse(bg, 0, 0, size, size);
                    using (var track = new System.Drawing.Pen(System.Drawing.Color.FromArgb(80, 255, 255, 255), pw))
                        g.DrawEllipse(track, c - r, c - r, 2 * r, 2 * r);
                    double p = Math.Max(0, Math.Min(100, value));
                    if (any && p > 0)
                    {
                        var col = p >= 90 ? System.Drawing.Color.FromArgb(229, 72, 77)
                                : p >= 75 ? System.Drawing.Color.FromArgb(242, 184, 75) : System.Drawing.Color.FromArgb(74, 143, 231);
                        using (var arc = new System.Drawing.Pen(col, pw))
                        {
                            arc.StartCap = arc.EndCap = System.Drawing.Drawing2D.LineCap.Round;
                            g.DrawArc(arc, c - r, c - r, 2 * r, 2 * r, -90, (float)(p * 3.6));
                        }
                    }
                    string t = any ? Math.Round(value).ToString(Inv) : "–";
                    float fs = size * (t.Length >= 3 ? 0.34f : 0.46f);
                    using (var font = new System.Drawing.Font("Segoe UI", fs, System.Drawing.FontStyle.Bold, System.Drawing.GraphicsUnit.Pixel))
                    using (var sf = new System.Drawing.StringFormat { Alignment = System.Drawing.StringAlignment.Center, LineAlignment = System.Drawing.StringAlignment.Center })
                        g.DrawString(t, font, System.Drawing.Brushes.White, new System.Drawing.RectangleF(0, 0.5f, size, size), sf);
                }
                IntPtr h = bmp.GetHicon();
                var old = trayHandle;
                tray.Icon = System.Drawing.Icon.FromHandle(h);
                trayHandle = h;
                if (old != IntPtr.Zero) DestroyIcon(old);
            }
        }

        static string ShortName(Account a)
        {
            string s = a.Name;
            if (string.IsNullOrEmpty(s) && a.Email != null) s = a.Email.Split('@')[0];
            if (string.IsNullOrEmpty(s)) s = a.ProviderName;
            return s.Length > 12 ? s.Substring(0, 11) + "…" : s;
        }

        void ApplyCollapsed()
        {
            if (setCollapsed && !accounts.Any(x => x.NeedLogin))   // stay expanded while a login button is needed
            {
                var now = DateTime.Now;
                body.Visibility = Visibility.Collapsed;
                settingsBtn.Visibility = Visibility.Collapsed;
                headerRow.Margin = new Thickness(0);
                card.Padding = new Thickness(14, 8, 12, 8);
                header.Text = "Usage";
                minIcon.Text = "▢";
                rings.Children.Clear();
                foreach (var a in accounts)
                {
                    bool has = a.Data != null && a.Data.Windows.Count > 0;
                    double max = 0;
                    var tip = new StringBuilder(a.Display + (a.Email != null ? " · " + a.Email : ""));
                    // Claude: the ring shows the limit chosen in the settings (default Weekly · all models); ChatGPT: its highest
                    if (has)
                    {
                        max = RingValue(a, now);
                        foreach (var w in a.Data.Windows)
                        {
                            string rt;
                            tip.Append("\n" + w.Label + ": " + EffectivePct(w, now, out rt).ToString("0", Inv) + "%");
                        }
                        bool soon;
                        string resets = ResetText(a.Data, now, out soon);
                        if (resets.Length > 0) tip.Append("\n" + resets);
                    }
                    else tip.Append("\nChưa có số liệu");
                    rings.Children.Add(Ring(max, has, ShortName(a), a.IsCodex ? "#FF6FD3B4" : "#FFEBA58E", tip.ToString()));
                }
                rings.Visibility = Visibility.Visible;
                Win.SizeToContent = SizeToContent.WidthAndHeight;
                Win.Width = double.NaN;
            }
            else
            {
                body.Visibility = Visibility.Visible;
                settingsBtn.Visibility = Visibility.Visible;
                headerRow.Margin = new Thickness(0, 0, 0, 12);
                card.Padding = new Thickness(16, 12, 16, 12);
                header.Text = "Plan usage limits";
                minIcon.Text = "—";
                rings.Visibility = Visibility.Collapsed;
                Win.SizeToContent = SizeToContent.Height;
                Win.Width = gridWidth * setScale;
            }
            if (updater != null) updater.RefreshUi();
        }

        WidgetUpdate.Updater updater;
        bool updateBalloon;   // the last tray balloon was the update notice
    }
}

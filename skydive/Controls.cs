using System;
using System.Collections.Generic;
using System.Windows.Automation;
using System.Runtime.InteropServices;
using System.Text;
using System.Diagnostics;

class Controls {
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(System.Drawing.Point point);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr h, uint flags);

    // Only the browser's own toolbar qualifies. A page can label an edit
    // control "address bar", so reject every path through a web document.
    static bool MatchesSearch(AutomationElement root, string expected) {
        var field = AutomationElement.FocusedElement;
        if (field == null || (expected != null && String.IsNullOrWhiteSpace(expected))) return false;
        var c = field.Current;
        if (c.ControlType != ControlType.Edit || c.IsPassword || c.IsOffscreen ||
            !c.IsEnabled || !c.HasKeyboardFocus || c.ProcessId != root.Current.ProcessId) return false;
        if (c.AutomationId != "addressEditBox" && c.AutomationId != "urlbar-input" &&
            c.ClassName != "OmniboxViewViews" && c.ClassName != "OmniboxView") return false;
        bool toolbar = false;
        var node = field;
        for (int depth = 0; depth < 32; depth++) {
            node = TreeWalker.RawViewWalker.GetParent(node);
            if (node == null || node.Current.ControlType == ControlType.Document) return false;
            if (node.Current.ControlType == ControlType.ToolBar) toolbar = true;
            if (!Automation.Compare(node, root)) continue;
            object value;
            return toolbar && field.TryGetCurrentPattern(ValuePattern.Pattern, out value)
                && !((ValuePattern)value).Current.IsReadOnly
                && (expected == null || ((ValuePattern)value).Current.Value == expected)
                && Automation.Compare(field, AutomationElement.FocusedElement);
        }
        return false;
    }

    [MTAThread]
    static int Main(string[] args) {
        SetProcessDPIAware();
        var hwnd = new IntPtr(long.Parse(args[0]));
        if (GetForegroundWindow() != hwnd) return 1;
        var clock = Stopwatch.StartNew();
        var walker = TreeWalker.ControlViewWalker;
        var queue = new Queue<AutomationElement>();
        var root = AutomationElement.FromHandle(hwnd);
        bool web = args.Length > 1 && args[1] == "web";
        if (args.Length > 1 && args[1] == "url") {
            var docs = root.FindAll(TreeScope.Descendants, new AndCondition(
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
                new PropertyCondition(AutomationElement.IsOffscreenProperty, false)));
            if (docs.Count != 1) return 1;
            foreach (AutomationElement doc in docs) {
                object pattern;
                if (!doc.TryGetCurrentPattern(ValuePattern.Pattern, out pattern)) continue;
                Uri url;
                if (!Uri.TryCreate(((ValuePattern)pattern).Current.Value, UriKind.Absolute, out url)
                    || url.Scheme != "https" || url.UserInfo.Length != 0) continue;
                if (GetForegroundWindow() != hwnd) return 1;
                Console.OutputEncoding = new UTF8Encoding(false);
                Console.Write(url.GetLeftPart(UriPartial.Path));
                return 0;
            }
            return 1;
        }
        bool search = args.Length > 1 && args[1] == "search";
        bool address = args.Length > 1 && args[1] == "address";
        bool page = args.Length > 1 && args[1] == "page";
        if (web || search || address || page) {
            // Never return browser chrome, other tabs, URLs or input values to the model.
            var selected = root.FindFirst(TreeScope.Descendants, new AndCondition(
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TabItem),
                new PropertyCondition(SelectionItemPattern.IsSelectedProperty, true)));
            var document = root.FindFirst(TreeScope.Descendants, new AndCondition(
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
                new PropertyCondition(AutomationElement.IsOffscreenProperty, false)));
            if (GetForegroundWindow() != hwnd) return 1;
            if (search || address) {
                // Input arrives over stdin, never on the command line. Do not
                // return text from the focused field or any other control.
                Console.InputEncoding = new UTF8Encoding(false);
                if (selected == null || !MatchesSearch(root, address ? null : Console.In.ReadToEnd())
                        || GetForegroundWindow() != hwnd) return 1;
                Console.Write(address ? "ADDRESS" : "SEARCH");
            }
            if (page) Console.Write("PAGE");
            Console.WriteLine("@{0}\t{1}", selected == null ? "" : string.Join(".",selected.GetRuntimeId()),
                              document == null ? "" : string.Join(".",document.GetRuntimeId()));
            if (!web) return 0;
            if (document == null) return 0;
            root = document;
            clock.Restart();
        }
        queue.Enqueue(root);
        int visited = 0, emitted = 0;
        while (queue.Count > 0 && visited < 400 && emitted < 48 && clock.ElapsedMilliseconds < 550) {
            var parent = queue.Dequeue();
            try {
                for (var e = walker.GetFirstChild(parent); e != null && visited++ < 400 &&
                        clock.ElapsedMilliseconds < 550; e = walker.GetNextSibling(e)) {
                    var c = e.Current;
                    if (c.IsPassword || c.IsOffscreen || !c.IsEnabled) continue;
                    var t = c.ControlType;
                    if (t != ControlType.Edit) queue.Enqueue(e);
                    if (t != ControlType.Button && t != ControlType.Hyperlink &&
                        t != ControlType.CheckBox && t != ControlType.MenuItem &&
                        t != ControlType.TabItem && t != ControlType.RadioButton &&
                        !(web && (t == ControlType.Edit || t == ControlType.ComboBox ||
                                   t == ControlType.ListItem))) continue;
                    var r = c.BoundingRectangle;
                    if (r.IsEmpty || r.Width < 6 || r.Height < 6) continue;
                    int x = (int)(r.Left+r.Width/2), y = (int)(r.Top+r.Height/2);
                    if (GetAncestor(WindowFromPoint(new System.Drawing.Point(x,y)),2) != hwnd) continue;
                    string name = c.Name.Trim();
                    if (name.Length == 0 || name.Length > 80) continue;
                    string id = string.Join(".", e.GetRuntimeId());
                    Console.WriteLine("{0}\t{1}\t{2}\t{3}\t{4}", id, x, y,
                        t.ProgrammaticName, Convert.ToBase64String(Encoding.UTF8.GetBytes(name)));
                    if (++emitted == 48) break;
                }
            } catch (ElementNotAvailableException) {} catch (InvalidOperationException) {}
        }
        return GetForegroundWindow() == hwnd ? 0 : 1;
    }
}

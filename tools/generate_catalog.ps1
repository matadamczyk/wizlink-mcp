# Builds wizlink_mcp/data/activities.json from the installed Wizlink Designer assemblies.
# Uses metadata only (no activity is instantiated), so it works without the Designer running.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tools\generate_catalog.ps1
param(
    [string]$WizlinkDir = "C:\Program Files (x86)\First Byte\WizlinkDesigner2",
    [string]$OutFile = (Join-Path $PSScriptRoot "..\wizlink_mcp\data\activities.json")
)
$ErrorActionPreference = 'Stop'

$source = @"
using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Collections.Generic;
using System.Web.Script.Serialization;

public static class WizlinkCatalog
{
    static string _dir;

    static Assembly Resolve(object sender, ResolveEventArgs e)
    {
        var name = new AssemblyName(e.Name).Name;
        if (name.EndsWith(".resources")) return null;
        var loaded = AppDomain.CurrentDomain.GetAssemblies().FirstOrDefault(a => a.GetName().Name == name);
        if (loaded != null) return loaded;
        var p = Path.Combine(_dir, name + ".dll");
        return File.Exists(p) ? Assembly.LoadFrom(p) : null;
    }

    static string Friendly(Type t)
    {
        if (t == null) return "?";
        if (t.IsGenericType)
        {
            var n = t.Name.Substring(0, t.Name.IndexOf((char)96));
            return n + "<" + string.Join(", ", t.GetGenericArguments().Select(Friendly)) + ">";
        }
        if (t.IsArray) return Friendly(t.GetElementType()) + "[]";
        return t.Name;
    }

    static string AttrArg(MemberInfo m, string attrName)
    {
        try
        {
            foreach (var a in CustomAttributeData.GetCustomAttributes(m))
            {
                if (a.AttributeType.Name != attrName) continue;
                if (a.ConstructorArguments.Count > 0 && a.ConstructorArguments[0].Value != null)
                    return a.ConstructorArguments[0].Value.ToString();
                return "";
            }
        }
        catch { }
        return null;
    }

    // Wizlink enums use EnumDisplayConverter: XAML stores [Display(Name=...)] when present, else the field name.
    static string[] EnumXamlValues(Type enumType)
    {
        var values = new List<string>();
        foreach (var f in enumType.GetFields(BindingFlags.Public | BindingFlags.Static))
        {
            string v = f.Name;
            try
            {
                foreach (var a in CustomAttributeData.GetCustomAttributes(f))
                {
                    if (a.AttributeType.Name != "DisplayAttribute") continue;
                    foreach (var na in a.NamedArguments)
                        if (na.MemberName == "Name" && na.TypedValue.Value != null) v = na.TypedValue.Value.ToString();
                }
            }
            catch { }
            values.Add(v);
        }
        return values.ToArray();
    }

    static bool IsActivity(Type t)
    {
        for (var b = t; b != null; b = b.BaseType)
            if (b.FullName == "System.Activities.Activity") return true;
        return false;
    }

    // Properties defined by WF itself that the user never sets in a scenario.
    static readonly HashSet<string> Skip = new HashSet<string> {
        "Id", "Implementation", "Constraints", "ImplementationVersion", "Result", "ResultType"
    };

    public static string Build(string dir)
    {
        _dir = dir;
        AppDomain.CurrentDomain.AssemblyResolve += Resolve;
        var asms = new[] { "WorkflowActivities", "ActivityDesigners" }
            .Select(n => Path.Combine(dir, n + ".dll")).Where(File.Exists).Select(Assembly.LoadFrom).ToList();

        var list = new List<object>();
        foreach (var asm in asms)
        {
            Type[] types;
            try { types = asm.GetTypes(); }
            catch (ReflectionTypeLoadException ex) { types = ex.Types.Where(x => x != null).ToArray(); }

            foreach (var t in types.Where(x => x.IsPublic && !x.IsAbstract && !x.IsGenericTypeDefinition && IsActivity(x)))
            {
                if (t.GetConstructor(Type.EmptyTypes) == null) continue;
                var props = new List<object>();
                foreach (var p in t.GetProperties(BindingFlags.Public | BindingFlags.Instance))
                {
                    if (!p.CanWrite || p.GetSetMethod() == null) continue;
                    if (p.DeclaringType.Assembly.GetName().Name == "System.Activities" && p.Name != "DisplayName") continue;
                    if (Skip.Contains(p.Name) && p.DeclaringType.Assembly.GetName().Name == "System.Activities") continue;
                    bool hidden = AttrArg(p, "BrowsableAttribute") == "False";
                    var pt = p.PropertyType;
                    string direction = "property";
                    Type valueType = pt;
                    if (pt.IsGenericType)
                    {
                        var g = pt.GetGenericTypeDefinition().Name;
                        if (g.StartsWith("InArgument")) direction = "in";
                        else if (g.StartsWith("OutArgument")) direction = "out";
                        else if (g.StartsWith("InOutArgument")) direction = "inout";
                        if (direction != "property") valueType = pt.GetGenericArguments()[0];
                    }
                    var d = new Dictionary<string, object> {
                        { "name", p.Name },
                        { "direction", direction },
                        { "type", Friendly(valueType) },
                        { "declared_in", p.DeclaringType.Name }
                    };
                    var cat = AttrArg(p, "CategoryAttribute"); if (!string.IsNullOrEmpty(cat)) d["category"] = cat;
                    var desc = AttrArg(p, "DescriptionAttribute"); if (!string.IsNullOrEmpty(desc)) d["description"] = desc;
                    var dn = AttrArg(p, "DisplayNameAttribute"); if (!string.IsNullOrEmpty(dn)) d["display_name"] = dn;
                    if (AttrArg(p, "RequiredArgumentAttribute") != null) d["required"] = true;
                    if (hidden) d["hidden"] = true;
                    if (valueType.IsEnum) d["enum"] = EnumXamlValues(valueType);
                    else if (!valueType.IsPrimitive && valueType != typeof(string) && direction == "property" && !valueType.IsValueType)
                        d["complex"] = valueType.FullName;
                    props.Add(d);
                }
                var entry = new Dictionary<string, object> {
                    { "name", t.Name },
                    { "namespace", t.Namespace },
                    { "assembly", asm.GetName().Name },
                    { "base", t.BaseType != null ? t.BaseType.Name : null },
                    { "properties", props.OrderBy(x => ((Dictionary<string, object>)x)["name"]).ToList() }
                };
                var tdn = AttrArg(t, "DisplayNameAttribute"); if (!string.IsNullOrEmpty(tdn)) entry["display_name"] = tdn;
                var tdesc = AttrArg(t, "DescriptionAttribute"); if (!string.IsNullOrEmpty(tdesc)) entry["description"] = tdesc;
                list.Add(entry);
            }
        }
        var ser = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
        return ser.Serialize(new Dictionary<string, object> {
            { "wizlink_version", FileVersionInfo(dir) },
            { "activities", list.OrderBy(x => ((Dictionary<string, object>)x)["namespace"] + "." + ((Dictionary<string, object>)x)["name"]).ToList() }
        });
    }

    static string FileVersionInfo(string dir)
    {
        var exe = Path.Combine(dir, "WizlinkDesigner.exe");
        return File.Exists(exe) ? System.Diagnostics.FileVersionInfo.GetVersionInfo(exe).FileVersion : null;
    }
}
"@

Add-Type -TypeDefinition $source -ReferencedAssemblies System.Activities, System.Xaml, System.Core, System.Web.Extensions
$json = [WizlinkCatalog]::Build($WizlinkDir)
$dirOut = Split-Path $OutFile -Parent
New-Item -ItemType Directory -Force $dirOut | Out-Null
[System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Output "Wrote $OutFile"

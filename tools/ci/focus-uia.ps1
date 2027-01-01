# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# What a UI Automation client reads of one window: one window handle in, one line of JSON out, either
# {"name":..,"type":..,"focusable":..,"focused":..,"full":..} or {"error":..}. TestFocusIsSeenAndRead (daemon/helper)
# runs it in Windows PowerShell 5.1 as a process of its own, as a screen reader is one (docs/ci.md). It only reads.
param([Parameter(Mandatory)][long]$Handle)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false

# The COM interfaces of UI Automation, declared up to the method that is called: the order is the vtable's.
Add-Type -TypeDefinition @'
using System; using System.Runtime.InteropServices;
namespace FocusUia {
  [ComImport, Guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IUia { void a1(); void a2(); void a3();
    [PreserveSig] int ElementFromHandle(IntPtr h, out IEl e); }
  [ComImport, Guid("d22108aa-8ac5-49a5-837b-37bbb3d7591e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IEl { void b1(); void b2(); void b3(); void b4(); void b5(); void b6(); void b7();
    [PreserveSig] int GetCurrentPropertyValue(int id, [MarshalAs(UnmanagedType.Struct)] out object v); }
  public static class P {
    static object Prop(IEl e, int id) {
      object v; Marshal.ThrowExceptionForHR(e.GetCurrentPropertyValue(id, out v)); return v; }
    // Name, ControlType, IsKeyboardFocusable, HasKeyboardFocus, FullDescription
    public static object[] Read(long h) {
      var uia = (IUia)Activator.CreateInstance(Type.GetTypeFromCLSID(new Guid("ff48dba4-60ef-4201-aa87-54103eef594e")));
      IEl e; Marshal.ThrowExceptionForHR(uia.ElementFromHandle(new IntPtr(h), out e));
      if (e == null) throw new InvalidOperationException("no element");
      return new object[] { Prop(e, 30005), Prop(e, 30003), Prop(e, 30009), Prop(e, 30008), Prop(e, 30159) }; } } }
'@

try {
    $v = [FocusUia.P]::Read($Handle)
    $out = [ordered]@{ name = [string]$v[0]; type = [int]$v[1]; focusable = [bool]$v[2]; focused = [bool]$v[3]; full = [string]$v[4] }
} catch {
    $out = @{ error = "$($_.Exception.Message)" }
}
$out | ConvertTo-Json -Compress

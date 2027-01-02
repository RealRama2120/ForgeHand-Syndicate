/* The dxgi specific facts for this proxy build, kept in
   one place so another proxy name can be built later by
   swapping this header and the export list in dxgi_proxy.c:
   the file name the proxy is installed under, and the real
   system DLL it forwards to. Both are dxgi.dll here: the
   proxy sits in the game folder under that name, and the
   genuine file is loaded from the system folder by
   absolute path. */
#ifndef FH_PROXY_CONFIG_H
#define FH_PROXY_CONFIG_H

#define FH_PROXY_DLL_NAME L"dxgi.dll"
#define FH_REAL_DLL_NAME L"dxgi.dll"

#endif

// PolyVault 3D — Native Windows Explorer IThumbnailProvider COM Shell Extension (x64)
// Runs isolated out-of-process in dllhost.exe COM surrogate.
// Invokes PolyVault 3D (--render-thumb) to render studio 3D thumbnails for .drc, .step, .3mf, .stl, etc.

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <objbase.h>
#include <shlwapi.h>
#include <thumbcache.h>
#include <propsys.h>
#include <gdiplus.h>

#include <atomic>
#include <cwchar>
#include <new>
#include <string>

#pragma comment(linker, "/EXPORT:DllGetClassObject,PRIVATE")
#pragma comment(linker, "/EXPORT:DllCanUnloadNow,PRIVATE")

// {8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}
static const CLSID CLSID_PolyVaultThumbProvider = {
    0x8e64d3a1, 0x7f42, 0x4b9e, {0xa5, 0xc1, 0x3d, 0x9f, 0x2e, 0x8b, 0x4c, 0x70}
};

static std::atomic<long> g_dllRefCount{0};
static std::atomic<unsigned long long> g_tempCounter{0};

static bool ReadRegistryCommandPrefix(std::wstring &outCmd) {
    HKEY hKey = nullptr;
    if (RegOpenKeyExW(HKEY_CURRENT_USER, L"Software\\PolyVault3D\\ThumbProvider", 0, KEY_READ, &hKey) != ERROR_SUCCESS) {
        return false;
    }
    DWORD type = 0;
    DWORD cbData = 0;
    bool ok = false;
    if (RegQueryValueExW(hKey, L"CommandPrefix", nullptr, &type, nullptr, &cbData) == ERROR_SUCCESS &&
        (type == REG_SZ || type == REG_EXPAND_SZ) && cbData > sizeof(wchar_t)) {
        std::wstring buf(cbData / sizeof(wchar_t), L'\0');
        if (RegQueryValueExW(hKey, L"CommandPrefix", nullptr, &type, reinterpret_cast<LPBYTE>(&buf[0]), &cbData) == ERROR_SUCCESS) {
            while (!buf.empty() && buf.back() == L'\0') {
                buf.pop_back();
            }
            if (!buf.empty()) {
                outCmd = buf;
                ok = true;
            }
        }
    }
    RegCloseKey(hKey);
    return ok;
}

class PolyVaultThumbProvider final : public IInitializeWithFile, public IThumbnailProvider {
public:
    PolyVaultThumbProvider() : m_refCount(1) {
        g_dllRefCount.fetch_add(1, std::memory_order_relaxed);
    }

    ~PolyVaultThumbProvider() {
        g_dllRefCount.fetch_sub(1, std::memory_order_relaxed);
    }

    // IUnknown
    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IThumbnailProvider)) {
            *ppv = static_cast<IThumbnailProvider *>(this);
        } else if (IsEqualIID(riid, IID_IInitializeWithFile)) {
            *ppv = static_cast<IInitializeWithFile *>(this);
        } else {
            *ppv = nullptr;
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }

    IFACEMETHODIMP_(ULONG) AddRef() override {
        return static_cast<ULONG>(m_refCount.fetch_add(1, std::memory_order_relaxed) + 1);
    }

    IFACEMETHODIMP_(ULONG) Release() override {
        long next = m_refCount.fetch_sub(1, std::memory_order_acq_rel) - 1;
        if (next == 0) {
            delete this;
            return 0;
        }
        return static_cast<ULONG>(next);
    }

    // IInitializeWithFile
    IFACEMETHODIMP Initialize(LPCWSTR pszFilePath, DWORD /*grfMode*/) override {
        if (!pszFilePath || !pszFilePath[0]) {
            return E_INVALIDARG;
        }
        if (!m_filePath.empty()) {
            return HRESULT_FROM_WIN32(ERROR_ALREADY_INITIALIZED);
        }
        m_filePath = pszFilePath;
        return S_OK;
    }

    // IThumbnailProvider
    IFACEMETHODIMP GetThumbnail(UINT cx, HBITMAP *phbmp, WTS_ALPHATYPE *pdwAlpha) override {
        if (!phbmp || !pdwAlpha) {
            return E_POINTER;
        }
        *phbmp = nullptr;
        *pdwAlpha = WTSAT_UNKNOWN;

        if (m_filePath.empty()) {
            return E_UNEXPECTED;
        }

        std::wstring cmdPrefix;
        if (!ReadRegistryCommandPrefix(cmdPrefix)) {
            return E_FAIL;
        }

        wchar_t tempDir[MAX_PATH] = {};
        if (GetTempPathW(MAX_PATH, tempDir) == 0) {
            return E_FAIL;
        }

        unsigned long long seq = g_tempCounter.fetch_add(1, std::memory_order_relaxed);
        wchar_t tempPng[MAX_PATH] = {};
        swprintf_s(
            tempPng,
            MAX_PATH,
            L"%spv_thumb_%lu_%llu_%llu.png",
            tempDir,
            GetCurrentProcessId(),
            static_cast<unsigned long long>(GetTickCount64()),
            seq
        );

        UINT clampedSize = cx;
        if (clampedSize < 64) {
            clampedSize = 64;
        } else if (clampedSize > 512) {
            clampedSize = 512;
        }

        std::wstring cmdLine = cmdPrefix + L" --render-thumb \"" + m_filePath + L"\" --thumb-out \"" + tempPng +
                               L"\" --thumb-size " + std::to_wstring(clampedSize);

        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;

        PROCESS_INFORMATION pi{};
        std::wstring mutableCmd = cmdLine;
        BOOL started = CreateProcessW(
            nullptr,
            &mutableCmd[0],
            nullptr,
            nullptr,
            FALSE,
            CREATE_NO_WINDOW,
            nullptr,
            nullptr,
            &si,
            &pi
        );
        if (!started) {
            return E_FAIL;
        }

        DWORD waitRes = WaitForSingleObject(pi.hProcess, 12000);
        DWORD exitCode = 1;
        if (waitRes == WAIT_OBJECT_0) {
            GetExitCodeProcess(pi.hProcess, &exitCode);
        } else {
            TerminateProcess(pi.hProcess, 1);
        }
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);

        if (waitRes != WAIT_OBJECT_0 || exitCode != 0) {
            DeleteFileW(tempPng);
            return E_FAIL;
        }

        Gdiplus::GdiplusStartupInput gdipInput;
        ULONG_PTR gdipToken = 0;
        if (Gdiplus::GdiplusStartup(&gdipToken, &gdipInput, nullptr) != Gdiplus::Ok) {
            DeleteFileW(tempPng);
            return E_FAIL;
        }

        HRESULT hr = E_FAIL;
        {
            Gdiplus::Bitmap bmp(tempPng);
            if (bmp.GetLastStatus() == Gdiplus::Ok) {
                HBITMAP hbmp = nullptr;
                if (bmp.GetHBITMAP(Gdiplus::Color(10, 13, 20), &hbmp) == Gdiplus::Ok && hbmp != nullptr) {
                    *phbmp = hbmp;
                    *pdwAlpha = WTSAT_RGB;
                    hr = S_OK;
                }
            }
        }

        Gdiplus::GdiplusShutdown(gdipToken);
        DeleteFileW(tempPng);
        return hr;
    }

private:
    std::atomic<long> m_refCount;
    std::wstring m_filePath;
};

class PolyVaultClassFactory final : public IClassFactory {
public:
    PolyVaultClassFactory() : m_refCount(1) {
        g_dllRefCount.fetch_add(1, std::memory_order_relaxed);
    }

    ~PolyVaultClassFactory() {
        g_dllRefCount.fetch_sub(1, std::memory_order_relaxed);
    }

    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IClassFactory)) {
            *ppv = static_cast<IClassFactory *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    IFACEMETHODIMP_(ULONG) AddRef() override {
        return static_cast<ULONG>(m_refCount.fetch_add(1, std::memory_order_relaxed) + 1);
    }

    IFACEMETHODIMP_(ULONG) Release() override {
        long next = m_refCount.fetch_sub(1, std::memory_order_acq_rel) - 1;
        if (next == 0) {
            delete this;
            return 0;
        }
        return static_cast<ULONG>(next);
    }

    IFACEMETHODIMP CreateInstance(IUnknown *pUnkOuter, REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        *ppv = nullptr;
        if (pUnkOuter != nullptr) {
            return CLASS_E_NOAGGREGATION;
        }
        auto *provider = new (std::nothrow) PolyVaultThumbProvider();
        if (!provider) {
            return E_OUTOFMEMORY;
        }
        HRESULT hr = provider->QueryInterface(riid, ppv);
        provider->Release();
        return hr;
    }

    IFACEMETHODIMP LockServer(BOOL fLock) override {
        if (fLock) {
            g_dllRefCount.fetch_add(1, std::memory_order_relaxed);
        } else {
            g_dllRefCount.fetch_sub(1, std::memory_order_relaxed);
        }
        return S_OK;
    }

private:
    std::atomic<long> m_refCount;
};

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void **ppv) {
    if (!ppv) {
        return E_POINTER;
    }
    *ppv = nullptr;
    if (!IsEqualCLSID(rclsid, CLSID_PolyVaultThumbProvider)) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    auto *factory = new (std::nothrow) PolyVaultClassFactory();
    if (!factory) {
        return E_OUTOFMEMORY;
    }
    HRESULT hr = factory->QueryInterface(riid, ppv);
    factory->Release();
    return hr;
}

STDAPI DllCanUnloadNow(void) {
    return (g_dllRefCount.load(std::memory_order_acquire) == 0) ? S_OK : S_FALSE;
}

BOOL APIENTRY DllMain(HMODULE hModule, DWORD ul_reason_for_call, LPVOID /*lpReserved*/) {
    if (ul_reason_for_call == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(hModule);
    }
    return TRUE;
}

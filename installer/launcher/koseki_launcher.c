#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <shlobj.h>
#include <knownfolders.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#include "miniz.h"

/*
 * koseki.exe launcher.
 *
 * The Python runtime and aviutl_koseki.py are stored as a ZIP archive
 * appended to this executable.  On first launch (and after an update)
 * the archive is extracted below %LOCALAPPDATA%\AviutlKoseki and the
 * bundled pythonw.exe is started.  The settings file is always the
 * koseki.json next to koseki.exe itself, which the setup places in the
 * same folder as aviutl.exe.
 */

static void show_error(const wchar_t *message) {
    MessageBoxW(NULL, message, L"Aviutl戸籍謄本", MB_OK | MB_ICONERROR);
}

static wchar_t *dup_wcs(const wchar_t *s) {
    size_t len = wcslen(s) + 1;
    wchar_t *copy = (wchar_t *)malloc(len * sizeof(wchar_t));
    if (copy) memcpy(copy, s, len * sizeof(wchar_t));
    return copy;
}

static wchar_t *join_path(const wchar_t *a, const wchar_t *b) {
    size_t alen = wcslen(a);
    size_t blen = wcslen(b);
    int need_sep = alen > 0 && a[alen - 1] != L'\\' && a[alen - 1] != L'/';
    wchar_t *out = (wchar_t *)malloc((alen + blen + 2) * sizeof(wchar_t));
    if (!out) return NULL;
    memcpy(out, a, alen * sizeof(wchar_t));
    if (need_sep) out[alen++] = L'\\';
    memcpy(out + alen, b, (blen + 1) * sizeof(wchar_t));
    return out;
}

static wchar_t *dir_name(const wchar_t *path) {
    const wchar_t *slash = wcsrchr(path, L'\\');
    const wchar_t *forward = wcsrchr(path, L'/');
    if (forward > slash) slash = forward;
    if (!slash) return dup_wcs(L".");
    if (slash == path) return dup_wcs(L"\\");
    /* Keep "C:\" intact. */
    if (slash == path + 2 && path[1] == L':') {
        wchar_t *out = (wchar_t *)malloc(4 * sizeof(wchar_t));
        if (out) {
            memcpy(out, path, 3 * sizeof(wchar_t));
            out[3] = L'\0';
        }
        return out;
    }
    size_t len = (size_t)(slash - path);
    wchar_t *out = (wchar_t *)malloc((len + 1) * sizeof(wchar_t));
    if (out) {
        memcpy(out, path, len * sizeof(wchar_t));
        out[len] = L'\0';
    }
    return out;
}

static int path_exists(const wchar_t *path) {
    return GetFileAttributesW(path) != INVALID_FILE_ATTRIBUTES;
}

static int ensure_dir(const wchar_t *path) {
    if (!path || !*path) return 0;
    DWORD attr = GetFileAttributesW(path);
    if (attr != INVALID_FILE_ATTRIBUTES) {
        return (attr & FILE_ATTRIBUTE_DIRECTORY) != 0;
    }
    wchar_t *copy = dup_wcs(path);
    if (!copy) return 0;
    /* Create parents first.  Skip drive / UNC prefixes. */
    wchar_t *p = copy;
    if (wcslen(copy) >= 3 && copy[1] == L':' && copy[2] == L'\\') {
        p = copy + 3;
    } else if (copy[0] == L'\\' && copy[1] == L'\\') {
        int seen = 0;
        p = copy + 2;
        while (*p && seen < 2) {
            if (*p == L'\\') seen++;
            p++;
        }
    }
    for (; *p; p++) {
        if (*p == L'\\' || *p == L'/') {
            wchar_t saved = *p;
            *p = L'\0';
            if (!CreateDirectoryW(copy, NULL) &&
                GetLastError() != ERROR_ALREADY_EXISTS) {
                *p = saved;
                free(copy);
                return 0;
            }
            *p = saved;
        }
    }
    int ok = CreateDirectoryW(copy, NULL) ||
             GetLastError() == ERROR_ALREADY_EXISTS;
    free(copy);
    return ok;
}

static int delete_tree(const wchar_t *path) {
    DWORD attr = GetFileAttributesW(path);
    if (attr == INVALID_FILE_ATTRIBUTES) return 1;
    if (!(attr & FILE_ATTRIBUTE_DIRECTORY)) {
        SetFileAttributesW(path, FILE_ATTRIBUTE_NORMAL);
        return DeleteFileW(path) != 0;
    }
    wchar_t *pattern = join_path(path, L"*");
    if (!pattern) return 0;
    WIN32_FIND_DATAW fd;
    HANDLE find = FindFirstFileW(pattern, &fd);
    free(pattern);
    if (find != INVALID_HANDLE_VALUE) {
        do {
            if (wcscmp(fd.cFileName, L".") == 0 ||
                wcscmp(fd.cFileName, L"..") == 0) {
                continue;
            }
            wchar_t *child = join_path(path, fd.cFileName);
            if (child) {
                delete_tree(child);
                free(child);
            }
        } while (FindNextFileW(find, &fd));
        FindClose(find);
    }
    SetFileAttributesW(path, FILE_ATTRIBUTE_NORMAL);
    return RemoveDirectoryW(path) != 0;
}

static int read_entire_file(const wchar_t *path, unsigned char **out,
                            size_t *out_size) {
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL,
                              OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER size;
    if (!GetFileSizeEx(file, &size) || size.QuadPart <= 0 ||
        size.QuadPart > 512LL * 1024 * 1024) {
        CloseHandle(file);
        return 0;
    }
    unsigned char *buf = (unsigned char *)malloc((size_t)size.QuadPart);
    if (!buf) {
        CloseHandle(file);
        return 0;
    }
    size_t done = 0;
    while (done < (size_t)size.QuadPart) {
        DWORD chunk = 0;
        DWORD want = (DWORD)((size_t)size.QuadPart - done > 1048576
                                 ? 1048576
                                 : (size_t)size.QuadPart - done);
        if (!ReadFile(file, buf + done, want, &chunk, NULL) || chunk == 0) {
            free(buf);
            CloseHandle(file);
            return 0;
        }
        done += chunk;
    }
    CloseHandle(file);
    *out = buf;
    *out_size = done;
    return 1;
}

static uint32_t read_u32le(const unsigned char *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint16_t read_u16le(const unsigned char *p) {
    return (uint16_t)(p[0] | (p[1] << 8));
}

static int find_payload(const unsigned char *data, size_t size,
                        size_t *payload_offset, size_t *payload_size) {
    if (size < 22) return 0;
    size_t scan = size > 66000 ? 66000 : size;
    size_t start = size - scan;
    for (size_t i = size - 22 + 1; i-- > start;) {
        if (memcmp(data + i, "PK\x05\x06", 4) != 0) continue;
        uint16_t comment_len = read_u16le(data + i + 20);
        if (i + 22 + comment_len != size) continue;
        uint32_t cd_size = read_u32le(data + i + 12);
        uint32_t cd_offset = read_u32le(data + i + 16);
        if ((size_t)cd_size + cd_offset > i) continue;
        size_t zip_start = i - cd_size - cd_offset;
        if (zip_start + 4 > size ||
            memcmp(data + zip_start, "PK\x03\x04", 4) != 0) {
            continue;
        }
        *payload_offset = zip_start;
        *payload_size = size - zip_start;
        return 1;
    }
    return 0;
}

static uint64_t hash_payload(const unsigned char *data, size_t size) {
    uint64_t hash = 1469598103934665603ULL;
    for (size_t i = 0; i < size; i++) {
        hash ^= data[i];
        hash *= 1099511628211ULL;
    }
    hash ^= (uint64_t)size;
    hash *= 1099511628211ULL;
    return hash;
}

static wchar_t *utf8_to_wide(const char *s) {
    int len = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
    if (len <= 0) return NULL;
    wchar_t *out = (wchar_t *)malloc((size_t)len * sizeof(wchar_t));
    if (!out) return NULL;
    if (!MultiByteToWideChar(CP_UTF8, 0, s, -1, out, len)) {
        free(out);
        return NULL;
    }
    return out;
}

static int valid_entry_name(const char *name) {
    if (!name || !*name) return 0;
    if (name[0] == '/' || name[0] == '\\') return 0;
    if (strchr(name, ':') || strchr(name, '\\')) return 0;
    const char *p = name;
    while (*p) {
        const char *slash = strchr(p, '/');
        size_t len = slash ? (size_t)(slash - p) : strlen(p);
        if ((len == 1 && p[0] == '.') ||
            (len == 2 && p[0] == '.' && p[1] == '.')) {
            return 0;
        }
        if (!slash) break;
        p = slash + 1;
    }
    return 1;
}

static int write_file(const wchar_t *path, const void *data, size_t size) {
    wchar_t *parent = dir_name(path);
    if (!parent || !ensure_dir(parent)) {
        free(parent);
        return 0;
    }
    free(parent);
    HANDLE file = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS,
                              FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) return 0;
    const unsigned char *p = (const unsigned char *)data;
    size_t done = 0;
    while (done < size) {
        DWORD written = 0;
        DWORD want = (DWORD)(size - done > 1048576 ? 1048576 : size - done);
        if (!WriteFile(file, p + done, want, &written, NULL) ||
            written == 0) {
            CloseHandle(file);
            return 0;
        }
        done += written;
    }
    return CloseHandle(file) != 0;
}

static int extract_payload(const unsigned char *payload, size_t payload_size,
                           const wchar_t *dest_dir) {
    mz_zip_archive zip;
    memset(&zip, 0, sizeof(zip));
    if (!mz_zip_reader_init_mem(&zip, payload, payload_size, 0)) return 0;
    int ok = ensure_dir(dest_dir);
    mz_uint count = mz_zip_reader_get_num_files(&zip);
    for (mz_uint i = 0; ok && i < count; i++) {
        mz_zip_archive_file_stat stat;
        if (!mz_zip_reader_file_stat(&zip, i, &stat)) {
            ok = 0;
            break;
        }
        if (!valid_entry_name(stat.m_filename)) {
            ok = 0;
            break;
        }
        wchar_t *rel = utf8_to_wide(stat.m_filename);
        if (!rel) {
            ok = 0;
            break;
        }
        for (wchar_t *p = rel; *p; p++) {
            if (*p == L'/') *p = L'\\';
        }
        size_t rel_len = wcslen(rel);
        while (rel_len > 0 && rel[rel_len - 1] == L'\\') {
            rel[--rel_len] = L'\0';
        }
        wchar_t *dest = join_path(dest_dir, rel);
        free(rel);
        if (!dest) {
            ok = 0;
            break;
        }
        if (mz_zip_reader_is_file_a_directory(&zip, i)) {
            ok = ensure_dir(dest);
        } else {
            size_t file_size = 0;
            void *buf = mz_zip_reader_extract_to_heap(&zip, i, &file_size, 0);
            if (!buf && file_size != 0) {
                ok = 0;
            } else {
                ok = write_file(dest, buf, file_size);
            }
            mz_free(buf);
        }
        free(dest);
    }
    mz_zip_reader_end(&zip);
    return ok;
}

static int runtime_complete(const wchar_t *runtime_dir) {
    wchar_t *marker = join_path(runtime_dir, L".koseki-runtime-complete");
    wchar_t *pythonw = join_path(runtime_dir, L"pythonw.exe");
    wchar_t *script = join_path(runtime_dir, L"aviutl_koseki.py");
    int ok = marker && pythonw && script && path_exists(marker) &&
             path_exists(pythonw) && path_exists(script);
    free(marker);
    free(pythonw);
    free(script);
    return ok;
}

static wchar_t *get_runtime_dir(uint64_t hash) {
    PWSTR local_app_data = NULL;
    wchar_t *base = NULL;
    if (SUCCEEDED(SHGetKnownFolderPath(&FOLDERID_LocalAppData, 0, NULL,
                                       &local_app_data))) {
        base = dup_wcs(local_app_data);
        CoTaskMemFree(local_app_data);
    }
    if (!base) {
        wchar_t temp[MAX_PATH];
        DWORD len = GetTempPathW(MAX_PATH, temp);
        if (len == 0 || len >= MAX_PATH) return NULL;
        base = dup_wcs(temp);
    }
    if (!base) return NULL;
    wchar_t leaf[96];
    wsprintfW(leaf, L"AviutlKoseki\\runtime-%016I64x", hash);
    wchar_t *out = join_path(base, leaf);
    free(base);
    return out;
}

static int prepare_runtime(const unsigned char *payload, size_t payload_size,
                           uint64_t hash, wchar_t **runtime_dir_out) {
    wchar_t *runtime_dir = get_runtime_dir(hash);
    if (!runtime_dir) return 0;
    *runtime_dir_out = runtime_dir;
    if (runtime_complete(runtime_dir)) return 1;

    wchar_t mutex_name[96];
    wsprintfW(mutex_name, L"Local\\AviutlKoseki-%016I64x", hash);
    HANDLE mutex = CreateMutexW(NULL, FALSE, mutex_name);
    if (mutex) {
        WaitForSingleObject(mutex, 120000);
    }
    int ok = runtime_complete(runtime_dir);
    if (!ok) {
        wchar_t *parent = dir_name(runtime_dir);
        if (parent) ensure_dir(parent);
        free(parent);
        if (path_exists(runtime_dir)) delete_tree(runtime_dir);

        wchar_t suffix[96];
        wsprintfW(suffix, L".tmp-%lu-%lu", GetCurrentProcessId(),
                  GetTickCount());
        size_t len = wcslen(runtime_dir) + wcslen(suffix) + 1;
        wchar_t *tmp_dir = (wchar_t *)malloc(len * sizeof(wchar_t));
        if (tmp_dir) {
            wcscpy(tmp_dir, runtime_dir);
            wcscat(tmp_dir, suffix);
            ok = extract_payload(payload, payload_size, tmp_dir);
            if (ok) {
                wchar_t *marker =
                    join_path(tmp_dir, L".koseki-runtime-complete");
                char marker_text[40];
                wsprintfA(marker_text, "%016I64x\n", hash);
                ok = marker && write_file(marker, marker_text,
                                          strlen(marker_text));
                free(marker);
            }
            if (ok && !MoveFileExW(tmp_dir, runtime_dir,
                                   MOVEFILE_WRITE_THROUGH)) {
                ok = runtime_complete(runtime_dir);
                delete_tree(tmp_dir);
            } else if (!ok) {
                delete_tree(tmp_dir);
            }
            free(tmp_dir);
        }
    }
    if (mutex) {
        ReleaseMutex(mutex);
        CloseHandle(mutex);
    }
    return ok && runtime_complete(runtime_dir);
}

struct strbuf {
    wchar_t *data;
    size_t len;
    size_t cap;
};

static int sb_append_n(struct strbuf *sb, const wchar_t *s, size_t n) {
    if (sb->len + n + 1 > sb->cap) {
        size_t cap = sb->cap ? sb->cap : 256;
        while (cap < sb->len + n + 1) cap *= 2;
        wchar_t *next = (wchar_t *)realloc(sb->data, cap * sizeof(wchar_t));
        if (!next) return 0;
        sb->data = next;
        sb->cap = cap;
    }
    memcpy(sb->data + sb->len, s, n * sizeof(wchar_t));
    sb->len += n;
    sb->data[sb->len] = L'\0';
    return 1;
}

static int sb_append(struct strbuf *sb, const wchar_t *s) {
    return sb_append_n(sb, s, wcslen(s));
}

static int sb_append_quoted(struct strbuf *sb, const wchar_t *arg) {
    if (!sb_append(sb, L"\"")) return 0;
    size_t backslashes = 0;
    for (const wchar_t *p = arg; *p; p++) {
        if (*p == L'\\') {
            backslashes++;
            continue;
        }
        if (*p == L'"') {
            for (size_t i = 0; i < backslashes * 2 + 1; i++) {
                if (!sb_append(sb, L"\\")) return 0;
            }
            if (!sb_append(sb, L"\"")) return 0;
        } else {
            for (size_t i = 0; i < backslashes; i++) {
                if (!sb_append(sb, L"\\")) return 0;
            }
            if (!sb_append_n(sb, p, 1)) return 0;
        }
        backslashes = 0;
    }
    for (size_t i = 0; i < backslashes * 2; i++) {
        if (!sb_append(sb, L"\\")) return 0;
    }
    return sb_append(sb, L"\"");
}

int WINAPI WinMain(HINSTANCE instance, HINSTANCE prev_instance,
                   LPSTR cmd_line, int show_cmd) {
    (void)instance;
    (void)prev_instance;
    (void)cmd_line;
    (void)show_cmd;

    wchar_t exe_path[MAX_PATH * 4];
    DWORD exe_len = GetModuleFileNameW(NULL, exe_path,
                                       MAX_PATH * 4);
    if (exe_len == 0 || exe_len >= MAX_PATH * 4) {
        show_error(L"koseki.exe の場所を取得できなかった。");
        return 1;
    }
    wchar_t *exe_dir = dir_name(exe_path);
    unsigned char *exe_data = NULL;
    size_t exe_size = 0;
    size_t payload_offset = 0;
    size_t payload_size = 0;
    if (!exe_dir || !read_entire_file(exe_path, &exe_data, &exe_size) ||
        !find_payload(exe_data, exe_size, &payload_offset, &payload_size)) {
        show_error(L"koseki.exe が壊れている。セットアップをやり直してほしい。");
        free(exe_dir);
        free(exe_data);
        return 1;
    }
    const unsigned char *payload = exe_data + payload_offset;
    uint64_t hash = hash_payload(payload, payload_size);
    wchar_t *runtime_dir = NULL;
    if (!prepare_runtime(payload, payload_size, hash, &runtime_dir)) {
        show_error(L"実行用ファイルの展開に失敗した。");
        free(runtime_dir);
        free(exe_dir);
        free(exe_data);
        return 1;
    }
    free(exe_data);

    wchar_t *pythonw = join_path(runtime_dir, L"pythonw.exe");
    wchar_t *script = join_path(runtime_dir, L"aviutl_koseki.py");
    wchar_t *config = join_path(exe_dir, L"koseki.json");
    wchar_t *tcl = join_path(runtime_dir, L"tcl\\tcl8.6");
    wchar_t *tk = join_path(runtime_dir, L"tcl\\tk8.6");
    wchar_t *log_path = join_path(runtime_dir, L"last-error.log");
    if (!pythonw || !script || !config || !tcl || !tk || !log_path) {
        show_error(L"メモリが足りない。");
        return 1;
    }
    SetEnvironmentVariableW(L"AVIUTL_KOSEKI_CONFIG", config);
    SetEnvironmentVariableW(L"AVIUTL_KOSEKI_EXE", exe_path);
    SetEnvironmentVariableW(L"PYTHONHOME", runtime_dir);
    SetEnvironmentVariableW(L"TCL_LIBRARY", tcl);
    SetEnvironmentVariableW(L"TK_LIBRARY", tk);
    SetEnvironmentVariableW(L"PYTHONDONTWRITEBYTECODE", L"1");
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");

    int argc = 0;
    wchar_t **argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    struct strbuf command = {0};
    int ok = sb_append_quoted(&command, pythonw) &&
             sb_append(&command, L" ") &&
             sb_append_quoted(&command, script);
    for (int i = 1; ok && argv && i < argc; i++) {
        ok = sb_append(&command, L" ") &&
             sb_append_quoted(&command, argv[i]);
    }
    if (!ok) {
        show_error(L"起動コマンドを作れなかった。");
        return 1;
    }

    SECURITY_ATTRIBUTES sa;
    memset(&sa, 0, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    HANDLE log = CreateFileW(log_path, GENERIC_WRITE, FILE_SHARE_READ, &sa,
                             CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    memset(&startup, 0, sizeof(startup));
    memset(&process, 0, sizeof(process));
    startup.cb = sizeof(startup);
    if (log != INVALID_HANDLE_VALUE) {
        startup.dwFlags |= STARTF_USESTDHANDLES;
        startup.hStdOutput = log;
        startup.hStdError = log;
        startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    }
    BOOL created = CreateProcessW(pythonw, command.data, NULL, NULL, TRUE, 0,
                                  NULL, NULL, &startup, &process);
    if (log != INVALID_HANDLE_VALUE) CloseHandle(log);
    if (!created) {
        show_error(L"Aviutl戸籍謄本を起動できなかった。");
        return 1;
    }
    WaitForSingleObject(process.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(process.hProcess, &exit_code);
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    if (exit_code != 0) {
        wchar_t message[1024];
        wsprintfW(message,
                  L"Aviutl戸籍謄本が異常終了した。\nログ: %s", log_path);
        show_error(message);
    }
    return (int)exit_code;
}

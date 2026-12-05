/*
 * measure.aux2 - AviUtl2 用 編集時間記録プラグイン
 *
 * プロジェクトを開いている間の時間を数え、保存時に
 * PROJECT_FILE のプラグイン用データ領域へ記録する。
 * 新規プロジェクトでも、初期化（ロードハンドラ）時点から数える。
 * 記録は Aviutl戸籍謄本 が .aup2 から読み取る。
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* AviUtl2 SDK (plugin2.h) の構造体定義に合わせた最小定義 */

typedef struct PROJECT_FILE {
    const char *(*get_param_string)(const char *key);
    void (*set_param_string)(const char *key, const char *value);
    BOOL (*get_param_binary)(const char *key, void *data, int size);
    void (*set_param_binary)(const char *key, void *data, int size);
    void (*clear_params)(void);
    const wchar_t *(*get_project_file_path)(void);
    void (*clear_param)(const char *key);
    const char *(*get_param_table_string)(const char *table, const char *key);
    void (*set_param_table_string)(const char *table, const char *key,
                                   const char *value);
    BOOL (*get_param_table_binary)(const char *table, const char *key,
                                   void *data, int size);
    void (*set_param_table_binary)(const char *table, const char *key,
                                   void *data, int size);
    void (*clear_param_table)(const char *table);
} PROJECT_FILE;

typedef struct HOST_APP_TABLE {
    void (*set_plugin_information)(const wchar_t *information);
    void *register_input_plugin;
    void *register_output_plugin;
    void *register_filter_plugin;
    void *register_script_module;
    void *register_import_menu;
    void *register_export_menu;
    void *register_window_client;
    void *create_edit_handle;
    void (*register_project_load_handler)(
        void (*func_project_load)(PROJECT_FILE *project));
    void (*register_project_save_handler)(
        void (*func_project_save)(PROJECT_FILE *project));
} HOST_APP_TABLE;

typedef struct COMMON_PLUGIN_TABLE {
    const wchar_t *name;
    const wchar_t *information;
} COMMON_PLUGIN_TABLE;

static uint64_t g_base_seconds = 0;
static uint64_t g_session_start_tick = 0;
static uint64_t g_first_recorded = 0;
static uint32_t g_sessions = 0;
static int g_preexisting = 0;

static uint64_t now_unix(void) {
    FILETIME ft;
    GetSystemTimeAsFileTime(&ft);
    uint64_t t = ((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime;
    return (t - 116444736000000000ULL) / 10000000ULL;
}

static uint64_t parse_u64(const char *text, uint64_t fallback) {
    if (!text || !*text) return fallback;
    char *end = NULL;
    unsigned long long value = strtoull(text, &end, 10);
    if (end == text) return fallback;
    return (uint64_t)value;
}

static void format_u64(char *buffer, size_t size, uint64_t value) {
    /* snprintf のロケール依存を避けて自前で変換する */
    char digits[24];
    int count = 0;
    if (value == 0) digits[count++] = '0';
    while (value > 0) {
        digits[count++] = (char)('0' + (value % 10));
        value /= 10;
    }
    size_t pos = 0;
    while (count > 0 && pos + 1 < size) {
        buffer[pos++] = digits[--count];
    }
    buffer[pos] = '\0';
}

static void on_project_load(PROJECT_FILE *project) {
    const char *seconds = project->get_param_string("koseki_edit_seconds");
    if (seconds) {
        g_base_seconds = parse_u64(seconds, 0);
        g_sessions = (uint32_t)parse_u64(
            project->get_param_string("koseki_sessions"), 0) + 1;
        g_preexisting = parse_u64(
            project->get_param_string("koseki_preexisting"), 0) != 0;
        g_first_recorded = parse_u64(
            project->get_param_string("koseki_first_recorded"), now_unix());
    } else {
        /* 記録が無い場合、ファイルパスが既にあれば導入前の既存プロジェクト */
        const wchar_t *path = project->get_project_file_path
                                  ? project->get_project_file_path()
                                  : NULL;
        g_base_seconds = 0;
        g_sessions = 1;
        g_preexisting = (path && *path) ? 1 : 0;
        g_first_recorded = now_unix();
    }
    g_session_start_tick = GetTickCount64();
}

static void on_project_save(PROJECT_FILE *project) {
    uint64_t elapsed = 0;
    if (g_session_start_tick) {
        elapsed = (GetTickCount64() - g_session_start_tick) / 1000;
    }
    char buffer[32];
    project->set_param_string("koseki_version", "1");
    format_u64(buffer, sizeof(buffer), g_base_seconds + elapsed);
    project->set_param_string("koseki_edit_seconds", buffer);
    format_u64(buffer, sizeof(buffer), g_sessions ? g_sessions : 1);
    project->set_param_string("koseki_sessions", buffer);
    project->set_param_string("koseki_preexisting",
                              g_preexisting ? "1" : "0");
    format_u64(buffer, sizeof(buffer),
               g_first_recorded ? g_first_recorded : now_unix());
    project->set_param_string("koseki_first_recorded", buffer);
    format_u64(buffer, sizeof(buffer), now_unix());
    project->set_param_string("koseki_last_update", buffer);
}

__declspec(dllexport) COMMON_PLUGIN_TABLE *GetCommonPluginTable(void) {
    static COMMON_PLUGIN_TABLE table = {
        L"Aviutl\u6238\u7c4d\u9b30\u672c",
        L"measure.aux2 - edit time recorder for Aviutl Koseki",
    };
    return &table;
}

__declspec(dllexport) void RegisterPlugin(HOST_APP_TABLE *host) {
    g_session_start_tick = GetTickCount64();
    if (!host) return;
    if (host->register_project_load_handler) {
        host->register_project_load_handler(on_project_load);
    }
    if (host->register_project_save_handler) {
        host->register_project_save_handler(on_project_save);
    }
}

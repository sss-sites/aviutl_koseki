/*
 * measure.auf - AviUtl プロジェクトの編集時間を記録するフィルタプラグイン。
 *
 * AviUtl の plugins フォルダ（または AviUtl 本体と同じフォルダ）に入れる。
 * プロジェクトを開いている間、裏で編集時間を数え続け、
 * .aup 保存時にプラグインの拡張データとして一緒に保存される。
 * 新規プロジェクトでも、作った時点から数える。
 * 記録は Aviutl戸籍謄本 で読み取れる。
 */
#include <windows.h>
#include <stdint.h>
#include <string.h>
#include <time.h>

/* ---- AviUtl フィルタプラグイン用構造体（SDK のレイアウトに合わせた定義） ---- */

typedef struct FILTER_TAG FILTER;
typedef struct {
    int flag;
    void *ycp_edit;
    void *ycp_temp;
    int w, h;
    int max_w, max_h;
    int frame;
    int frame_n;
    int org_w, org_h;
    short *audiop;
    int audio_n;
    int audio_ch;
    void *pixelp;
    void *editp;
    int yc_size;
    int line_size;
    int reserve[8];
} FILTER_PROC_INFO;

typedef struct {
    int flag;
    int x, y;
    char *name;
    int track_n;
    char **track_name;
    int *track_default;
    int *track_s, *track_e;
    int check_n;
    char **check_name;
    int *check_default;
    BOOL (*func_proc)(FILTER *fp, FILTER_PROC_INFO *fpip);
    BOOL (*func_init)(FILTER *fp);
    BOOL (*func_exit)(FILTER *fp);
    BOOL (*func_update)(FILTER *fp, int status);
    BOOL (*func_WndProc)(HWND hwnd, UINT message, WPARAM wparam,
                         LPARAM lparam, void *editp, FILTER *fp);
    int *track, *check;
    void *ex_data_ptr;
    int ex_data_size;
    char *information;
    BOOL (*func_save_start)(FILTER *fp, int s, int e, void *editp);
    BOOL (*func_save_end)(FILTER *fp, void *editp);
    void *exfunc;
    HWND hwnd;
    HINSTANCE dll_hinst;
    void *ex_data_def;
    BOOL (*func_is_saveframe)(FILTER *fp, void *editp, int saveno,
                              int frame, int fps, int edit_flag, int inter);
    int reserve[6];
} FILTER_DLL;

struct FILTER_TAG {
    int flag;
    int x, y;
    char *name;
    int track_n;
    char **track_name;
    int *track_default;
    int *track_s, *track_e;
    int check_n;
    char **check_name;
    int *check_default;
    BOOL (*func_proc)(FILTER *fp, FILTER_PROC_INFO *fpip);
    BOOL (*func_init)(FILTER *fp);
    BOOL (*func_exit)(FILTER *fp);
    BOOL (*func_update)(FILTER *fp, int status);
    BOOL (*func_WndProc)(HWND hwnd, UINT message, WPARAM wparam,
                         LPARAM lparam, void *editp, FILTER *fp);
    int *track, *check;
    void *ex_data_ptr;
    int ex_data_size;
    char *information;
    BOOL (*func_save_start)(FILTER *fp, int s, int e, void *editp);
    BOOL (*func_save_end)(FILTER *fp, void *editp);
    void *exfunc;
    HWND hwnd;
    HINSTANCE dll_hinst;
    void *ex_data_def;
    BOOL (*func_is_saveframe)(FILTER *fp, void *editp, int saveno,
                              int frame, int fps, int edit_flag, int inter);
    int reserve[6];
};

#define FILTER_FLAG_EX_DATA       1024
#define FILTER_FLAG_NO_CONFIG     0x100000
#define FILTER_FLAG_ALWAYS_ACTIVE 4

#define WM_FILTER_FILE_OPEN  (WM_USER + 101)
#define WM_FILTER_FILE_CLOSE (WM_USER + 102)
#define WM_FILTER_INIT       (WM_USER + 103)
#define WM_FILTER_EXIT       (WM_USER + 104)

/* ---- 記録データ（.aup 内にこの形で保存される） ---- */

typedef struct {
    char magic[8];          /* "KOSEKI1" */
    uint32_t version;       /* 1 */
    uint32_t preexisting;   /* 導入以前からあるプロジェクトなら 1 */
    uint64_t edit_seconds;  /* 累計編集時間（秒） */
    uint64_t first_recorded;/* 記録開始時刻（unix time） */
    uint64_t last_update;   /* 最終更新時刻（unix time） */
    uint32_t sessions;      /* 開いた回数 */
    uint32_t reserved;
} KOSEKI_DATA;

static KOSEKI_DATA ex_data;
static KOSEKI_DATA ex_data_default; /* 全ゼロ＝記録なし */
static volatile BOOL running = FALSE;
static HANDLE timer_thread = NULL;
static FILTER *self_filter = NULL;

static void reset_record(BOOL preexisting)
{
    memset(&ex_data, 0, sizeof(ex_data));
    memcpy(ex_data.magic, "KOSEKI1", 8);
    ex_data.version = 1;
    ex_data.preexisting = preexisting ? 1 : 0;
    ex_data.first_recorded = (uint64_t)time(NULL);
    ex_data.last_update = ex_data.first_recorded;
    ex_data.sessions = 1;
}

static DWORD WINAPI timer_proc(LPVOID param)
{
    (void)param;
    while (running) {
        Sleep(1000);
        if (!running) break;
        if (memcmp(ex_data.magic, "KOSEKI1", 8) != 0) {
            /* 新規プロジェクト等で記録が無い状態から数え始める */
            reset_record(FALSE);
        }
        ex_data.edit_seconds += 1;
        ex_data.last_update = (uint64_t)time(NULL);
    }
    return 0;
}

static BOOL func_init(FILTER *fp)
{
    self_filter = fp;
    running = TRUE;
    timer_thread = CreateThread(NULL, 0, timer_proc, NULL, 0, NULL);
    return TRUE;
}

static BOOL func_exit(FILTER *fp)
{
    (void)fp;
    running = FALSE;
    if (timer_thread) {
        WaitForSingleObject(timer_thread, 2000);
        CloseHandle(timer_thread);
        timer_thread = NULL;
    }
    return TRUE;
}

static BOOL func_WndProc(HWND hwnd, UINT message, WPARAM wparam,
                         LPARAM lparam, void *editp, FILTER *fp)
{
    (void)hwnd; (void)wparam; (void)lparam; (void)editp; (void)fp;
    switch (message) {
    case WM_FILTER_FILE_OPEN:
        /* ファイルを開いた。記録データが無ければ導入以前のプロジェクト */
        if (memcmp(ex_data.magic, "KOSEKI1", 8) != 0) {
            reset_record(TRUE);
        } else {
            ex_data.sessions += 1;
        }
        break;
    case WM_FILTER_FILE_CLOSE:
        /* 閉じた後は新規プロジェクトとして数え直す */
        reset_record(FALSE);
        break;
    }
    return FALSE;
}

/* プラグイン名（Shift_JIS）。この名前で .aup 内のセクションになる */
static char plugin_name[] =
    "Aviutl\x8c\xcb\x90\xd0\x93\xa3\x96\x7b"; /* Aviutl戸籍謄本 */
static char plugin_info[] =
    "measure.auf - "
    "\x95\xd2\x8f\x57\x8e\x9e\x8a\xd4\x8b\x4c\x98\x5e"; /* 編集時間記録 */

static FILTER_DLL filter = {
    FILTER_FLAG_EX_DATA | FILTER_FLAG_NO_CONFIG | FILTER_FLAG_ALWAYS_ACTIVE,
    0, 0,
    plugin_name,
    0, NULL, NULL, NULL, NULL,
    0, NULL, NULL,
    NULL,           /* func_proc: 画像処理はしない */
    func_init,
    func_exit,
    NULL,           /* func_update */
    func_WndProc,
    NULL, NULL,
    &ex_data,
    sizeof(KOSEKI_DATA),
    plugin_info,
    NULL, NULL,
    NULL,           /* exfunc */
    NULL, NULL,
    &ex_data_default,
    NULL,
    {0, 0, 0, 0, 0, 0}
};

__declspec(dllexport) FILTER_DLL *GetFilterTable(void)
{
    return &filter;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved)
{
    (void)hinst; (void)reason; (void)reserved;
    return TRUE;
}

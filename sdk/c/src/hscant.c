#include "hscant.h"

#include <windows.h>
#include <winusb.h>
#include <cfgmgr32.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#ifndef ARRAY_SIZE
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#endif

#define BREQ_HOST_FORMAT 0
#define BREQ_BITTIMING 1
#define BREQ_MODE 2
#define BREQ_BT_CONST 4
#define BREQ_DEVICE_CONFIG 5
#define BREQ_DATA_BITTIMING 10
#define BREQ_BT_CONST_EXT 11
#define BREQ_SET_TERMINATION 12
#define BREQ_GET_TERMINATION 13
#define BREQ_BATCH_CAP 0x50
#define BATCH_CAP_VALUE 9

#define DEVMODE_RESET 0
#define DEVMODE_START 1

#define MODE_LISTEN_ONLY 0x01
#define MODE_HW_TIMESTAMP 0x10
#define MODE_FD 0x100

#define FLAG_FD 0x02
#define FLAG_BRS 0x04

#define FEATURE_FD (1u << 8)
#define FEATURE_TERMINATION (1u << 11)

#define CAN_EFF_FLAG 0x80000000u
#define CAN_RTR_FLAG 0x40000000u

#define RX_QUEUE_SIZE 256

static const GUID CANDLE_IF_GUID = {
    0xc15b4308, 0x04d3, 0x11e6, {0xb3, 0xea, 0x60, 0x57, 0x18, 0x9e, 0x64, 0x43}
};

static const int DLC_TO_LEN[16] = {0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64};

static int dlc_to_len(int dlc)
{
    return (dlc >= 0 && dlc < 16) ? DLC_TO_LEN[dlc] : 0;
}

static int len_to_dlc(int length, int fd)
{
    int limit = fd ? 64 : 8;
    if (length < 0 || length > limit) return -1;
    if (length <= 8) return length;
    if (!fd) return -1;
    for (int i = 9; i < 16; i++) {
        if (DLC_TO_LEN[i] == length) return i;
    }
    return -1;
}

typedef struct {
    uint32_t feature;
    uint32_t fclk_can;
    uint32_t tseg1_min;
    uint32_t tseg1_max;
    uint32_t tseg2_min;
    uint32_t tseg2_max;
    uint32_t sjw_max;
    uint32_t brp_min;
    uint32_t brp_max;
    uint32_t brp_inc;
} btc_t;

typedef struct {
    wchar_t path[512];
    int mi;
    wchar_t location[256];
} iface_entry_t;

typedef struct {
    wchar_t location[256];
    int count;
    wchar_t paths[HSCANT_MAX_CHANNELS][512];
    int mi[HSCANT_MAX_CHANNELS];
} group_t;

typedef struct {
    HANDLE file;
    WINUSB_INTERFACE_HANDLE iface;
    UCHAR interface_number;
    UCHAR ep_in;
    UCHAR ep_out;
    CRITICAL_SECTION write_lock;
} usb_iface_t;

typedef struct {
    hscant_frame_t frames[RX_QUEUE_SIZE];
    unsigned head;
    unsigned tail;
    unsigned count;
} rx_queue_t;

typedef struct {
    hscant_device_t *dev;
    int index;
    int channel_hint;
} reader_ctx_t;

struct hscant_device {
    hscant_device_info_t info;
    int mode;
    int channel_count;
    int interface_count;
    usb_iface_t usb[HSCANT_MAX_CHANNELS];
    HANDLE threads[HSCANT_MAX_CHANNELS];
    reader_ctx_t ctx[HSCANT_MAX_CHANNELS];
    volatile LONG stop;
    LONG echo_counter;
    int opened;

    CRITICAL_SECTION lock;
    HANDLE rx_event;
    rx_queue_t queues[HSCANT_MAX_CHANNELS];

    int channel_open[HSCANT_MAX_CHANNELS];
    int channel_fd[HSCANT_MAX_CHANNELS];
    int channel_listen_only[HSCANT_MAX_CHANNELS];

    uint32_t features;
    btc_t nom_btc;
    btc_t data_btc;

    int batch_limit;
    int batch_limit_queried;
};

static void wide_to_utf8(const wchar_t *src, char *dst, size_t dst_size)
{
    if (!dst || !dst_size) return;
    if (!src || !src[0]) {
        dst[0] = 0;
        return;
    }
    if (WideCharToMultiByte(CP_UTF8, 0, src, -1, dst, (int)dst_size, NULL, NULL) <= 0) {
        dst[0] = 0;
    } else {
        dst[dst_size - 1] = 0;
    }
}

static void utf8_to_wide(const char *src, wchar_t *dst, size_t dst_count)
{
    if (!dst || !dst_count) return;
    if (!src || !src[0]) {
        dst[0] = 0;
        return;
    }
    if (MultiByteToWideChar(CP_UTF8, 0, src, -1, dst, (int)dst_count) <= 0) {
        dst[0] = 0;
    } else {
        dst[dst_count - 1] = 0;
    }
}

static int parse_mi(const wchar_t *path)
{
    const wchar_t *p = wcsstr(path, L"&mi_");
    if (!p) return -1;
    p += 4;
    int value = 0;
    for (int i = 0; i < 2; i++) {
        wchar_t ch = p[i];
        int digit;
        if (ch >= L'0' && ch <= L'9') digit = ch - L'0';
        else if (ch >= L'a' && ch <= L'f') digit = ch - L'a' + 10;
        else if (ch >= L'A' && ch <= L'F') digit = ch - L'A' + 10;
        else return -1;
        value = value * 16 + digit;
    }
    return value;
}

static void resolve_location(const wchar_t *path, wchar_t *out, size_t out_count)
{
    wchar_t child[512];
    if (!out || !out_count) return;
    out[0] = 0;
    if (wcslen(path) >= ARRAY_SIZE(child)) return;
    wcscpy(child, path + 4);
    wchar_t *last = wcsrchr(child, L'#');
    if (last) *last = 0;
    for (wchar_t *p = child; *p; p++) {
        if (*p == L'#') *p = L'\\';
    }
    DEVINST dev, parent;
    if (CM_Locate_DevNodeW(&dev, child, 0) == CR_SUCCESS &&
        CM_Get_Parent(&parent, dev, 0) == CR_SUCCESS &&
        CM_Get_Device_IDW(parent, out, (ULONG)out_count, 0) == CR_SUCCESS) {
        return;
    }
    wcsncpy(out, child, out_count - 1);
    out[out_count - 1] = 0;
}

static int enumerate_interfaces(iface_entry_t *entries, int max_entries)
{
    ULONG size = 0;
    if (CM_Get_Device_Interface_List_SizeW(&size, (LPGUID)&CANDLE_IF_GUID, NULL, 0) != CR_SUCCESS || size == 0) {
        return 0;
    }
    wchar_t *buffer = (wchar_t *)malloc((size_t)size * sizeof(wchar_t));
    if (!buffer) return 0;
    int count = 0;
    if (CM_Get_Device_Interface_ListW((LPGUID)&CANDLE_IF_GUID, NULL, buffer, size, 0) == CR_SUCCESS) {
        const wchar_t *p = buffer;
        while (*p && count < max_entries) {
            size_t len = wcslen(p);
            if (len < 512 && _wcsnicmp(p, L"\\\\?\\usb#vid_1d50&pid_606f", 25) == 0) {
                int mi = parse_mi(p);
                if (mi >= 0 && mi < HSCANT_MAX_CHANNELS) {
                    wcscpy(entries[count].path, p);
                    entries[count].mi = mi;
                    resolve_location(p, entries[count].location, ARRAY_SIZE(entries[count].location));
                    count++;
                }
            }
            p += len + 1;
        }
    }
    free(buffer);
    return count;
}

static int group_interfaces(const iface_entry_t *entries, int count, group_t *groups, int max_groups)
{
    int group_count = 0;
    for (int i = 0; i < count; i++) {
        int target = -1;
        for (int g = 0; g < group_count; g++) {
            if (wcscmp(groups[g].location, entries[i].location) == 0) {
                target = g;
                break;
            }
        }
        if (target < 0) {
            if (group_count >= max_groups) continue;
            target = group_count++;
            wcscpy(groups[target].location, entries[i].location);
            groups[target].count = 0;
        }
        group_t *group = &groups[target];
        if (group->count >= HSCANT_MAX_CHANNELS) continue;
        int duplicate = 0;
        for (int k = 0; k < group->count; k++) {
            if (group->mi[k] == entries[i].mi) duplicate = 1;
        }
        if (duplicate) continue;
        wcscpy(group->paths[group->count], entries[i].path);
        group->mi[group->count] = entries[i].mi;
        group->count++;
    }

    int valid = 0;
    for (int g = 0; g < group_count; g++) {
        if (groups[g].count != 1 && groups[g].count != 4) continue;
        if (valid != g) groups[valid] = groups[g];
        valid++;
    }
    return valid;
}

static int ctrl_out(WINUSB_INTERFACE_HANDLE iface, UCHAR iface_number, UCHAR request, USHORT value,
                    const void *data, ULONG length)
{
    WINUSB_SETUP_PACKET setup;
    setup.RequestType = 0x41;
    setup.Request = request;
    setup.Value = value;
    setup.Index = iface_number;
    setup.Length = (USHORT)length;
    ULONG done = 0;
    if (!WinUsb_ControlTransfer(iface, setup, (PUCHAR)data, length, &done, NULL) || done != length) {
        return HSCANT_ERR_IO;
    }
    return HSCANT_OK;
}

static int ctrl_in(WINUSB_INTERFACE_HANDLE iface, UCHAR iface_number, UCHAR request, USHORT value,
                   void *data, ULONG length)
{
    WINUSB_SETUP_PACKET setup;
    setup.RequestType = 0xC1;
    setup.Request = request;
    setup.Value = value;
    setup.Index = iface_number;
    setup.Length = (USHORT)length;
    ULONG done = 0;
    if (!WinUsb_ControlTransfer(iface, setup, (PUCHAR)data, length, &done, NULL) || done != length) {
        return HSCANT_ERR_IO;
    }
    return HSCANT_OK;
}

static void usb_iface_close(usb_iface_t *usb)
{
    if (usb->iface) {
        WinUsb_Free(usb->iface);
        usb->iface = NULL;
    }
    if (usb->file && usb->file != INVALID_HANDLE_VALUE) {
        CloseHandle(usb->file);
        usb->file = NULL;
    }
}

static int usb_iface_open(const wchar_t *path, usb_iface_t *out)
{
    memset(out, 0, sizeof(*out));
    HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) {
        return HSCANT_ERR_BUSY;
    }
    WINUSB_INTERFACE_HANDLE iface = NULL;
    if (!WinUsb_Initialize(file, &iface)) {
        CloseHandle(file);
        return HSCANT_ERR_IO;
    }
    USB_INTERFACE_DESCRIPTOR desc;
    if (!WinUsb_QueryInterfaceSettings(iface, 0, &desc)) {
        WinUsb_Free(iface);
        CloseHandle(file);
        return HSCANT_ERR_IO;
    }
    UCHAR ep_in = 0, ep_out = 0;
    for (UCHAR i = 0; i < desc.bNumEndpoints; i++) {
        WINUSB_PIPE_INFORMATION pipe;
        if (!WinUsb_QueryPipe(iface, 0, i, &pipe)) continue;
        if (pipe.PipeType != UsbdPipeTypeBulk) continue;
        if (pipe.PipeId & 0x80) ep_in = pipe.PipeId;
        else ep_out = pipe.PipeId;
    }
    if (!ep_in || !ep_out) {
        WinUsb_Free(iface);
        CloseHandle(file);
        return HSCANT_ERR_IO;
    }
    ULONG timeout_in = 200;
    WinUsb_SetPipePolicy(iface, ep_in, PIPE_TRANSFER_TIMEOUT, sizeof(timeout_in), &timeout_in);
    ULONG timeout_out = 1000;
    WinUsb_SetPipePolicy(iface, ep_out, PIPE_TRANSFER_TIMEOUT, sizeof(timeout_out), &timeout_out);
    UCHAR raw = 1;
    WinUsb_SetPipePolicy(iface, ep_in, RAW_IO, sizeof(raw), &raw);
    out->file = file;
    out->iface = iface;
    out->interface_number = desc.bInterfaceNumber;
    out->ep_in = ep_in;
    out->ep_out = ep_out;
    InitializeCriticalSection(&out->write_lock);
    return HSCANT_OK;
}

static void read_string_desc(WINUSB_INTERFACE_HANDLE iface, UCHAR index, char *out, size_t out_size)
{
    wchar_t buf[128];
    ULONG got = 0;
    if (!out || !out_size) return;
    out[0] = 0;
    if (!WinUsb_GetDescriptor(iface, USB_STRING_DESCRIPTOR_TYPE, index, 0x0409,
                              (PUCHAR)buf, (ULONG)(sizeof(buf) - 2), &got) || got <= 2) {
        return;
    }
    size_t chars = (got - 2) / 2;
    if (chars >= ARRAY_SIZE(buf)) chars = ARRAY_SIZE(buf) - 1;
    buf[chars] = 0;
    wide_to_utf8(buf, out, out_size);
}

static void probe_group(const group_t *group, hscant_device_info_t *info)
{
    memset(info, 0, sizeof(*info));
    info->mode = (group->count == 4) ? HSCANT_MODE_4IF : HSCANT_MODE_1IF;
    info->interfaces = group->count;
    info->channels = 4;
    wide_to_utf8(group->location, info->location, sizeof(info->location));
    wide_to_utf8(group->paths[0], info->path, sizeof(info->path));
    snprintf(info->id, sizeof(info->id), "%.*s", (int)(sizeof(info->id) - 1), info->location);
    strncpy(info->product, "HScanT", sizeof(info->product) - 1);
    strncpy(info->manufacturer, "HScanT", sizeof(info->manufacturer) - 1);

    usb_iface_t usb;
    int rc = usb_iface_open(group->paths[0], &usb);
    if (rc != HSCANT_OK) {
        info->error = rc;
        return;
    }
    read_string_desc(usb.iface, 1, info->manufacturer, sizeof(info->manufacturer));
    read_string_desc(usb.iface, 2, info->product, sizeof(info->product));
    read_string_desc(usb.iface, 3, info->serial, sizeof(info->serial));

    uint8_t dconf[12];
    if (ctrl_in(usb.iface, usb.interface_number, BREQ_DEVICE_CONFIG, 1, dconf, sizeof(dconf)) == HSCANT_OK) {
        UCHAR icount = dconf[3];
        uint32_t sw = 0, hw = 0;
        memcpy(&sw, dconf + 4, 4);
        memcpy(&hw, dconf + 8, 4);
        if (sw) {
            snprintf(info->firmware, sizeof(info->firmware), "%u.%u.%u",
                     (sw >> 16) & 0xFF, (sw >> 8) & 0xFF, sw & 0xFF);
        }
        if (hw) {
            snprintf(info->hardware_version, sizeof(info->hardware_version), "0x%08X", hw);
        }
        if (info->mode == HSCANT_MODE_1IF && icount) {
            int channels = icount + 1;
            if (channels < 1) channels = 1;
            if (channels > 4) channels = 4;
            info->channels = channels;
        }
        uint32_t bt[10];
        if (ctrl_in(usb.iface, usb.interface_number, BREQ_BT_CONST, 0, bt, sizeof(bt)) == HSCANT_OK) {
            info->features = bt[0];
        }
    }
    usb_iface_close(&usb);
    DeleteCriticalSection(&usb.write_lock);
    if (info->serial[0]) {
        strncpy(info->id, info->serial, sizeof(info->id) - 1);
    }
}

int hscant_list_devices(hscant_device_info_t *infos, size_t max_infos, size_t *count)
{
    if (!count) return HSCANT_ERR_INVALID;
    *count = 0;
    if (!infos && max_infos) return HSCANT_ERR_INVALID;
    iface_entry_t entries[32];
    int n = enumerate_interfaces(entries, (int)ARRAY_SIZE(entries));
    group_t groups[16];
    int g = group_interfaces(entries, n, groups, (int)ARRAY_SIZE(groups));
    for (int i = 0; i < g; i++) {
        if ((size_t)i < max_infos) {
            probe_group(&groups[i], &infos[i]);
        }
    }
    *count = (size_t)g;
    return HSCANT_OK;
}

static void default_btc(btc_t *nom, btc_t *data)
{
    nom->feature = 0;
    nom->fclk_can = 80000000;
    nom->tseg1_min = 2;
    nom->tseg1_max = 256;
    nom->tseg2_min = 2;
    nom->tseg2_max = 128;
    nom->sjw_max = 128;
    nom->brp_min = 1;
    nom->brp_max = 512;
    nom->brp_inc = 1;
    data->feature = 0;
    data->fclk_can = 80000000;
    data->tseg1_min = 1;
    data->tseg1_max = 32;
    data->tseg2_min = 2;
    data->tseg2_max = 16;
    data->sjw_max = 16;
    data->brp_min = 1;
    data->brp_max = 32;
    data->brp_inc = 1;
}

static void load_bt_const(hscant_device_t *dev)
{
    uint32_t v[18];
    default_btc(&dev->nom_btc, &dev->data_btc);
    dev->features = 0;
    usb_iface_t *usb = &dev->usb[0];
    if (ctrl_in(usb->iface, usb->interface_number, BREQ_BT_CONST, 0, v, 40) == HSCANT_OK) {
        dev->features = v[0];
        dev->nom_btc.feature = v[0];
        dev->nom_btc.fclk_can = v[1];
        dev->nom_btc.tseg1_min = v[2];
        dev->nom_btc.tseg1_max = v[3];
        dev->nom_btc.tseg2_min = v[4];
        dev->nom_btc.tseg2_max = v[5];
        dev->nom_btc.sjw_max = v[6];
        dev->nom_btc.brp_min = v[7];
        dev->nom_btc.brp_max = v[8];
        dev->nom_btc.brp_inc = v[9] ? v[9] : 1;
    }
    if (ctrl_in(usb->iface, usb->interface_number, BREQ_BT_CONST_EXT, 0, v, 72) == HSCANT_OK) {
        dev->features = v[0];
        dev->nom_btc.feature = v[0];
        dev->nom_btc.fclk_can = v[1];
        dev->nom_btc.tseg1_min = v[2];
        dev->nom_btc.tseg1_max = v[3];
        dev->nom_btc.tseg2_min = v[4];
        dev->nom_btc.tseg2_max = v[5];
        dev->nom_btc.sjw_max = v[6];
        dev->nom_btc.brp_min = v[7];
        dev->nom_btc.brp_max = v[8];
        dev->nom_btc.brp_inc = v[9] ? v[9] : 1;
        dev->data_btc.feature = v[0];
        dev->data_btc.fclk_can = v[1];
        dev->data_btc.tseg1_min = v[10];
        dev->data_btc.tseg1_max = v[11];
        dev->data_btc.tseg2_min = v[12];
        dev->data_btc.tseg2_max = v[13];
        dev->data_btc.sjw_max = v[14];
        dev->data_btc.brp_min = v[15];
        dev->data_btc.brp_max = v[16];
        dev->data_btc.brp_inc = v[17] ? v[17] : 1;
    }
}

static double default_sample_point(uint32_t bitrate, int data_phase)
{
    if (data_phase) return bitrate >= 1000000 ? 0.75 : 0.8;
    if (bitrate >= 800000) return 0.75;
    if (bitrate > 500000) return 0.8;
    return 0.875;
}

static int calc_bittiming(const btc_t *btc, uint32_t bitrate, double sample_point, int data_phase,
                          hscant_timing_t *timing, uint32_t *prop_seg, uint32_t *phase_seg1,
                          uint32_t *phase_seg2, uint32_t *sjw, uint32_t *brp)
{
    if (bitrate == 0) return HSCANT_ERR_INVALID;
    double target = sample_point > 0 ? sample_point : default_sample_point(bitrate, data_phase);
    if (target < 0.1 || target > 0.95) return HSCANT_ERR_INVALID;

    int found = 0;
    double best_sp_err = 1e9, best_rate_err = 1e9, best_actual = 0, best_sp = 0;
    uint32_t best_seg1 = 0, best_seg2 = 0, best_brp = 0, best_total = 0;

    for (uint32_t b = btc->brp_min; b <= btc->brp_max; b += btc->brp_inc) {
        double total_d = (double)btc->fclk_can / ((double)b * (double)bitrate);
        uint32_t total = (uint32_t)(total_d + 0.5);
        if (total < 1 + btc->tseg1_min + btc->tseg2_min) continue;
        if (total > 1 + btc->tseg1_max + btc->tseg2_max) continue;
        double actual = (double)btc->fclk_can / ((double)b * (double)total);
        double rate_err = fabs(actual - (double)bitrate) / (double)bitrate;
        if (rate_err > 0.02) continue;
        for (uint32_t seg2 = btc->tseg2_min; seg2 <= btc->tseg2_max; seg2++) {
            if (total < 1 + seg2) continue;
            uint32_t seg1 = total - 1 - seg2;
            if (seg1 < btc->tseg1_min || seg1 > btc->tseg1_max) continue;
            double sp = (double)(1 + seg1) / (double)total;
            double sp_err = fabs(sp - target);
            int better = 0;
            if (!found) {
                better = 1;
            } else if (sp_err < best_sp_err - 1e-9) {
                better = 1;
            } else if (fabs(sp_err - best_sp_err) <= 1e-9 && rate_err < best_rate_err - 1e-9) {
                better = 1;
            } else if (fabs(sp_err - best_sp_err) <= 1e-9 && fabs(rate_err - best_rate_err) <= 1e-9 &&
                       total > best_total) {
                better = 1;
            }
            if (better) {
                found = 1;
                best_sp_err = sp_err;
                best_rate_err = rate_err;
                best_seg1 = seg1;
                best_seg2 = seg2;
                best_brp = b;
                best_total = total;
                best_actual = actual;
                best_sp = sp;
            }
        }
    }
    if (!found) return HSCANT_ERR_INVALID;

    uint32_t s = best_seg2;
    if (s > btc->sjw_max) s = btc->sjw_max;
    if (s > 4) s = 4;
    if (s < 1) s = 1;
    *prop_seg = 1;
    *phase_seg1 = best_seg1 - 1;
    *phase_seg2 = best_seg2;
    *sjw = s;
    *brp = best_brp;
    if (timing) {
        if (data_phase) {
            timing->actual_data_bitrate = (uint32_t)(best_actual + 0.5);
            timing->actual_data_sample_point = best_sp;
            timing->data_brp = best_brp;
            timing->data_tseg1 = best_seg1;
            timing->data_tseg2 = best_seg2;
        } else {
            timing->actual_bitrate = (uint32_t)(best_actual + 0.5);
            timing->actual_sample_point = best_sp;
            timing->nominal_brp = best_brp;
            timing->nominal_tseg1 = best_seg1;
            timing->nominal_tseg2 = best_seg2;
        }
    }
    return HSCANT_OK;
}

static uint32_t next_echo(hscant_device_t *dev)
{
    for (;;) {
        uint32_t echo = (uint32_t)InterlockedIncrement(&dev->echo_counter) - 1;
        if (echo != 0xFFFFFFFFu) return echo;
    }
}

static void parse_and_queue(hscant_device_t *dev, const uint8_t *raw, ULONG length, int channel_hint)
{
    if (length < 12) return;
    uint32_t echo_id = 0, can_id = 0;
    memcpy(&echo_id, raw, 4);
    memcpy(&can_id, raw + 4, 4);
    uint8_t dlc = raw[8];
    uint8_t frame_ch = raw[9];
    uint8_t gs_flags = raw[10];
    if (dlc > 15) return;
    int fd = (gs_flags & FLAG_FD) != 0;
    size_t base = 12 + (fd ? 64 : 8);
    if (length < base) return;

    int payload_len = dlc_to_len(dlc);
    if (!fd && payload_len > 8) payload_len = 8;
    if (payload_len < 0) return;

    int ts_size = (dev->mode == HSCANT_MODE_4IF) ? 8 : 4;
    uint64_t timestamp = 0;
    if (length >= base + (size_t)ts_size) {
        if (ts_size == 8) {
            memcpy(&timestamp, raw + base, 8);
        } else {
            uint32_t t32 = 0;
            memcpy(&t32, raw + base, 4);
            timestamp = t32;
        }
    }

    int ch = (dev->mode == HSCANT_MODE_4IF) ? channel_hint : (int)frame_ch;
    if (ch < 0 || ch >= dev->channel_count) ch = channel_hint;
    if (ch < 0 || ch >= dev->channel_count) return;

    hscant_frame_t frame;
    memset(&frame, 0, sizeof(frame));
    frame.can_id = can_id & 0x1FFFFFFFu;
    frame.echo_id = echo_id;
    frame.timestamp_us = timestamp;
    frame.dlc = dlc;
    frame.channel = (uint8_t)ch;
    frame.length = (uint8_t)payload_len;
    if (can_id & CAN_EFF_FLAG) frame.flags |= HSCANT_FLAG_EXT;
    if (can_id & CAN_RTR_FLAG) frame.flags |= HSCANT_FLAG_RTR;
    if (fd) frame.flags |= HSCANT_FLAG_FD;
    if (gs_flags & FLAG_BRS) frame.flags |= HSCANT_FLAG_BRS;
    if (payload_len > 0) memcpy(frame.data, raw + 12, (size_t)payload_len);

    EnterCriticalSection(&dev->lock);
    rx_queue_t *q = &dev->queues[ch];
    if (q->count == RX_QUEUE_SIZE) {
        q->head = (q->head + 1) % RX_QUEUE_SIZE;
        q->count--;
    }
    q->frames[q->tail] = frame;
    q->tail = (q->tail + 1) % RX_QUEUE_SIZE;
    q->count++;
    SetEvent(dev->rx_event);
    LeaveCriticalSection(&dev->lock);
}

static DWORD WINAPI reader_thread(LPVOID param)
{
    reader_ctx_t *ctx = (reader_ctx_t *)param;
    hscant_device_t *dev = ctx->dev;
    usb_iface_t *usb = &dev->usb[ctx->index];
    uint8_t buffer[512];
    while (!InterlockedCompareExchange(&dev->stop, 0, 0)) {
        ULONG got = 0;
        BOOL ok = WinUsb_ReadPipe(usb->iface, usb->ep_in, buffer, sizeof(buffer), &got, NULL);
        if (!ok) {
            DWORD err = GetLastError();
            if (InterlockedCompareExchange(&dev->stop, 0, 0)) break;
            if (err == ERROR_SEM_TIMEOUT || err == ERROR_TIMEOUT) continue;
            if (err == ERROR_OPERATION_ABORTED) break;
            Sleep(20);
            continue;
        }
        if (got) parse_and_queue(dev, buffer, got, ctx->channel_hint);
    }
    return 0;
}

static int write_packet(hscant_device_t *dev, int iface_index, const uint8_t *data, ULONG length)
{
    usb_iface_t *usb = &dev->usb[iface_index];
    ULONG done = 0;
    EnterCriticalSection(&usb->write_lock);
    BOOL ok = WinUsb_WritePipe(usb->iface, usb->ep_out, (PUCHAR)data, length, &done, NULL);
    LeaveCriticalSection(&usb->write_lock);
    if (!ok || done != length) return HSCANT_ERR_IO;
    return HSCANT_OK;
}

static int open_group(const group_t *group, hscant_device_t **out_device)
{
    hscant_device_t *dev = (hscant_device_t *)calloc(1, sizeof(*dev));
    if (!dev) return HSCANT_ERR_NO_MEMORY;
    dev->mode = (group->count == 4) ? HSCANT_MODE_4IF : HSCANT_MODE_1IF;
    dev->channel_count = 4;
    dev->interface_count = group->count;
    dev->batch_limit = 1;
    InitializeCriticalSection(&dev->lock);
    dev->rx_event = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (!dev->rx_event) {
        DeleteCriticalSection(&dev->lock);
        free(dev);
        return HSCANT_ERR_IO;
    }

    probe_group(group, &dev->info);
    for (int i = 0; i < group->count; i++) {
        int rc = usb_iface_open(group->paths[i], &dev->usb[i]);
        if (rc != HSCANT_OK) {
            for (int k = 0; k < i; k++) {
                usb_iface_close(&dev->usb[k]);
                DeleteCriticalSection(&dev->usb[k].write_lock);
            }
            CloseHandle(dev->rx_event);
            DeleteCriticalSection(&dev->lock);
            free(dev);
            return rc;
        }
    }

    uint32_t beef = 0x0000BEEFu;
    ctrl_out(dev->usb[0].iface, dev->usb[0].interface_number, BREQ_HOST_FORMAT, 1, &beef, sizeof(beef));
    load_bt_const(dev);

    for (int i = 0; i < group->count; i++) {
        dev->ctx[i].dev = dev;
        dev->ctx[i].index = i;
        dev->ctx[i].channel_hint = (dev->mode == HSCANT_MODE_4IF) ? i : 0;
        dev->threads[i] = CreateThread(NULL, 0, reader_thread, &dev->ctx[i], 0, NULL);
        if (!dev->threads[i]) {
            InterlockedExchange(&dev->stop, 1);
            for (int k = 0; k < i; k++) {
                WaitForSingleObject(dev->threads[k], 1500);
                CloseHandle(dev->threads[k]);
            }
            for (int k = 0; k < group->count; k++) {
                usb_iface_close(&dev->usb[k]);
                DeleteCriticalSection(&dev->usb[k].write_lock);
            }
            CloseHandle(dev->rx_event);
            DeleteCriticalSection(&dev->lock);
            free(dev);
            return HSCANT_ERR_IO;
        }
    }
    dev->opened = 1;
    *out_device = dev;
    return HSCANT_OK;
}

int hscant_open(const char *serial_or_path, hscant_device_t **device)
{
    if (!device) return HSCANT_ERR_INVALID;
    *device = NULL;
    iface_entry_t entries[32];
    int n = enumerate_interfaces(entries, (int)ARRAY_SIZE(entries));
    group_t groups[16];
    int g = group_interfaces(entries, n, groups, (int)ARRAY_SIZE(groups));

    int selected = -1;
    if (serial_or_path && serial_or_path[0]) {
        wchar_t wpath[512];
        utf8_to_wide(serial_or_path, wpath, ARRAY_SIZE(wpath));
        int prefix_matches = 0;
        size_t text_len = strlen(serial_or_path);
        for (int i = 0; i < g; i++) {
            hscant_device_info_t info;
            probe_group(&groups[i], &info);
            if (_stricmp(info.serial, serial_or_path) == 0 || _stricmp(info.id, serial_or_path) == 0 ||
                wcscmp(groups[i].paths[0], wpath) == 0) {
                selected = i;
                break;
            }
            if (info.serial[0] && text_len > 0 && _strnicmp(info.serial, serial_or_path, text_len) == 0) {
                selected = i;
                prefix_matches++;
            }
        }
        if (selected < 0) return HSCANT_ERR_NOT_FOUND;
        if (prefix_matches > 1) return HSCANT_ERR_INVALID;
    } else {
        if (g == 0) return HSCANT_ERR_NOT_FOUND;
        if (g > 1) return HSCANT_ERR_INVALID;
        selected = 0;
    }
    return open_group(&groups[selected], device);
}

void hscant_close(hscant_device_t *dev)
{
    if (!dev) return;
    if (dev->opened) {
        InterlockedExchange(&dev->stop, 1);
        for (int i = 0; i < dev->interface_count; i++) {
            if (dev->threads[i]) {
                WaitForSingleObject(dev->threads[i], 1500);
                CloseHandle(dev->threads[i]);
                dev->threads[i] = NULL;
            }
        }
        for (int ch = 0; ch < dev->channel_count; ch++) {
            if (dev->channel_open[ch]) {
                usb_iface_t *usb = &dev->usb[dev->mode == HSCANT_MODE_4IF ? ch : 0];
                uint32_t reset[2] = {DEVMODE_RESET, 0};
                ctrl_out(usb->iface, usb->interface_number, BREQ_MODE, (USHORT)ch, reset, sizeof(reset));
                dev->channel_open[ch] = 0;
            }
        }
        for (int i = 0; i < dev->interface_count; i++) {
            usb_iface_close(&dev->usb[i]);
            DeleteCriticalSection(&dev->usb[i].write_lock);
        }
        dev->opened = 0;
    }
    if (dev->rx_event) CloseHandle(dev->rx_event);
    DeleteCriticalSection(&dev->lock);
    free(dev);
}

int hscant_open_channel(hscant_device_t *dev, int channel, const hscant_channel_config_t *config,
                        hscant_timing_t *timing)
{
    if (!dev || !dev->opened) return HSCANT_ERR_INVALID;
    if (channel < 0 || channel >= dev->channel_count) return HSCANT_ERR_INVALID;
    hscant_channel_config_t cfg;
    if (config) cfg = *config;
    else hscant_channel_config_default(&cfg);
    if (cfg.bitrate == 0) cfg.bitrate = 500000;
    int fd = cfg.fd || cfg.data_bitrate > 0;
    if (fd && cfg.data_bitrate == 0) cfg.data_bitrate = cfg.bitrate;
    if (fd && !(dev->features & FEATURE_FD)) return HSCANT_ERR_UNSUPPORTED;
    if (cfg.termination >= 0 && !(dev->features & FEATURE_TERMINATION)) return HSCANT_ERR_UNSUPPORTED;

    hscant_timing_t t;
    memset(&t, 0, sizeof(t));
    uint32_t prop = 0, seg1 = 0, seg2 = 0, sjw = 0, brp = 0;
    int rc = calc_bittiming(&dev->nom_btc, cfg.bitrate, cfg.sample_point, 0, &t,
                            &prop, &seg1, &seg2, &sjw, &brp);
    if (rc != HSCANT_OK) return rc;
    uint32_t dprop = 0, dseg1 = 0, dseg2 = 0, dsjw = 0, dbrp = 0;
    if (fd) {
        rc = calc_bittiming(&dev->data_btc, cfg.data_bitrate, cfg.data_sample_point, 1, &t,
                            &dprop, &dseg1, &dseg2, &dsjw, &dbrp);
        if (rc != HSCANT_OK) return rc;
    }

    usb_iface_t *usb = &dev->usb[dev->mode == HSCANT_MODE_4IF ? channel : 0];
    if (dev->channel_open[channel]) {
        uint32_t reset[2] = {DEVMODE_RESET, 0};
        ctrl_out(usb->iface, usb->interface_number, BREQ_MODE, (USHORT)channel, reset, sizeof(reset));
    }
    uint32_t bt[5] = {prop, seg1, seg2, sjw, brp};
    rc = ctrl_out(usb->iface, usb->interface_number, BREQ_BITTIMING, (USHORT)channel, bt, sizeof(bt));
    if (rc != HSCANT_OK) return rc;
    if (fd) {
        uint32_t dbt[5] = {dprop, dseg1, dseg2, dsjw, dbrp};
        rc = ctrl_out(usb->iface, usb->interface_number, BREQ_DATA_BITTIMING, (USHORT)channel, dbt, sizeof(dbt));
        if (rc != HSCANT_OK) return rc;
    }
    uint32_t flags = MODE_HW_TIMESTAMP;
    if (fd) flags |= MODE_FD;
    if (cfg.listen_only) flags |= MODE_LISTEN_ONLY;
    uint32_t start[2] = {DEVMODE_START, flags};
    rc = ctrl_out(usb->iface, usb->interface_number, BREQ_MODE, (USHORT)channel, start, sizeof(start));
    if (rc != HSCANT_OK) return rc;

    dev->channel_open[channel] = 1;
    dev->channel_fd[channel] = fd;
    dev->channel_listen_only[channel] = cfg.listen_only ? 1 : 0;
    if (cfg.termination >= 0) {
        rc = hscant_set_termination(dev, channel, cfg.termination);
        if (rc != HSCANT_OK) return rc;
    }
    if (timing) *timing = t;
    return HSCANT_OK;
}

int hscant_close_channel(hscant_device_t *dev, int channel)
{
    if (!dev || !dev->opened) return HSCANT_ERR_INVALID;
    if (channel < 0 || channel >= dev->channel_count) return HSCANT_ERR_INVALID;
    if (!dev->channel_open[channel]) return HSCANT_OK;
    usb_iface_t *usb = &dev->usb[dev->mode == HSCANT_MODE_4IF ? channel : 0];
    uint32_t reset[2] = {DEVMODE_RESET, 0};
    int rc = ctrl_out(usb->iface, usb->interface_number, BREQ_MODE, (USHORT)channel, reset, sizeof(reset));
    dev->channel_open[channel] = 0;
    dev->channel_fd[channel] = 0;
    dev->channel_listen_only[channel] = 0;
    return rc;
}

int hscant_send(hscant_device_t *dev, const hscant_frame_t *frame, uint32_t *echo_id)
{
    if (!dev || !dev->opened || !frame) return HSCANT_ERR_INVALID;
    int ch = frame->channel;
    if (ch < 0 || ch >= dev->channel_count) return HSCANT_ERR_INVALID;
    if (!dev->channel_open[ch]) return HSCANT_ERR_INVALID;
    if (dev->channel_listen_only[ch]) return HSCANT_ERR_INVALID;
    int fd = (frame->flags & HSCANT_FLAG_FD) != 0;
    int rtr = (frame->flags & HSCANT_FLAG_RTR) != 0;
    int brs = (frame->flags & HSCANT_FLAG_BRS) != 0;
    if (fd && !dev->channel_fd[ch]) return HSCANT_ERR_INVALID;
    if (rtr && fd) return HSCANT_ERR_INVALID;
    if (brs && !fd) return HSCANT_ERR_INVALID;
    if (frame->can_id > 0x1FFFFFFFu) return HSCANT_ERR_INVALID;
    if (frame->length > HSCANT_MAX_DATA) return HSCANT_ERR_INVALID;

    uint8_t dlc = frame->dlc;
    if (dlc == 0 && frame->length > 0) {
        int computed = len_to_dlc((int)frame->length, fd);
        if (computed < 0) return HSCANT_ERR_INVALID;
        dlc = (uint8_t)computed;
    }
    if (dlc > (fd ? 15 : 8)) return HSCANT_ERR_INVALID;
    int payload_len = dlc_to_len(dlc);
    if (frame->length > (uint8_t)payload_len) return HSCANT_ERR_INVALID;

    uint8_t packet[12 + HSCANT_MAX_DATA];
    memset(packet, 0, sizeof(packet));
    uint32_t echo = next_echo(dev);
    uint32_t can_id = frame->can_id;
    if ((frame->flags & HSCANT_FLAG_EXT) || frame->can_id > 0x7FFu) can_id |= CAN_EFF_FLAG;
    if (rtr) can_id |= CAN_RTR_FLAG;
    uint8_t gs_flags = (uint8_t)((fd ? FLAG_FD : 0) | (brs ? FLAG_BRS : 0));
    memcpy(packet, &echo, 4);
    memcpy(packet + 4, &can_id, 4);
    packet[8] = dlc;
    packet[9] = (uint8_t)ch;
    packet[10] = gs_flags;
    packet[11] = 0;
    if (!rtr && frame->length > 0) memcpy(packet + 12, frame->data, frame->length);
    ULONG total = (ULONG)(12 + (fd ? 64 : 8));
    int iface_index = (dev->mode == HSCANT_MODE_4IF) ? ch : 0;
    int rc = write_packet(dev, iface_index, packet, total);
    if (rc != HSCANT_OK) return rc;
    if (echo_id) *echo_id = echo;
    return HSCANT_OK;
}

static int query_batch_limit(hscant_device_t *dev)
{
    if (dev->mode != HSCANT_MODE_1IF) return 1;
    if (!dev->batch_limit_queried) {
        uint8_t reply[8];
        int limit = 1;
        usb_iface_t *usb = &dev->usb[0];
        if (ctrl_in(usb->iface, usb->interface_number, BREQ_BATCH_CAP, BATCH_CAP_VALUE, reply, sizeof(reply)) == HSCANT_OK) {
            if (memcmp(reply, "HGB1", 4) == 0) {
                uint32_t cap = 0;
                memcpy(&cap, reply + 4, 4);
                if (cap >= 2 && cap <= 4) limit = (int)cap;
            }
        }
        dev->batch_limit = limit;
        dev->batch_limit_queried = 1;
    }
    return dev->batch_limit;
}

int hscant_max_batch_frames(hscant_device_t *dev)
{
    if (!dev || !dev->opened) return HSCANT_ERR_INVALID;
    return query_batch_limit(dev);
}

static int send_batch(hscant_device_t *dev, const hscant_frame_t *frames, size_t count)
{
    uint8_t packet[12 + 76 * HSCANT_MAX_CHANNELS];
    memset(packet, 0, sizeof(packet));
    memcpy(packet, "HGB1", 4);
    packet[8] = (uint8_t)count;
    packet[9] = 0xFF;
    for (size_t i = 0; i < count; i++) {
        const hscant_frame_t *f = &frames[i];
        uint8_t dlc = f->dlc;
        if (dlc == 0 && f->length > 0) {
            int computed = len_to_dlc((int)f->length, 1);
            if (computed < 0) return HSCANT_ERR_INVALID;
            dlc = (uint8_t)computed;
        }
        int payload_len = dlc_to_len(dlc);
        if (f->length > (uint8_t)payload_len) return HSCANT_ERR_INVALID;
        uint32_t echo = next_echo(dev);
        uint32_t can_id = f->can_id;
        if ((f->flags & HSCANT_FLAG_EXT) || f->can_id > 0x7FFu) can_id |= CAN_EFF_FLAG;
        uint8_t *p = packet + 12 + 76 * i;
        memcpy(p, &echo, 4);
        memcpy(p + 4, &can_id, 4);
        p[8] = dlc;
        p[9] = (uint8_t)f->channel;
        p[10] = FLAG_FD | FLAG_BRS;
        p[11] = 0;
        if (f->length > 0) memcpy(p + 12, f->data, f->length);
    }
    return write_packet(dev, 0, packet, (ULONG)(12 + 76 * count));
}

int hscant_send_frames(hscant_device_t *dev, const hscant_frame_t *frames, size_t count,
                       int batch_size, size_t *submitted)
{
    if (submitted) *submitted = 0;
    if (!dev || !dev->opened || (!frames && count)) return HSCANT_ERR_INVALID;
    if (batch_size < 1 || batch_size > 4) return HSCANT_ERR_INVALID;
    for (size_t i = 0; i < count; i++) {
        int ch = frames[i].channel;
        if (ch < 0 || ch >= dev->channel_count) return HSCANT_ERR_INVALID;
        if (!dev->channel_open[ch] || dev->channel_listen_only[ch]) return HSCANT_ERR_INVALID;
        if ((frames[i].flags & HSCANT_FLAG_FD) && !dev->channel_fd[ch]) return HSCANT_ERR_INVALID;
    }
    int limit = batch_size;
    if (limit > 1) {
        int cap = query_batch_limit(dev);
        if (cap < limit) limit = cap;
    }
    size_t sent = 0;
    while (sent < count) {
        size_t end = sent;
        while (end < count && (end - sent) < (size_t)limit) {
            const hscant_frame_t *f = &frames[end];
            if (!(f->flags & HSCANT_FLAG_FD) || !(f->flags & HSCANT_FLAG_BRS) || (f->flags & HSCANT_FLAG_RTR)) break;
            end++;
        }
        int rc;
        if (end - sent >= 2) {
            rc = send_batch(dev, &frames[sent], end - sent);
            if (rc != HSCANT_OK) {
                if (submitted) *submitted = sent;
                return rc;
            }
            sent = end;
        } else {
            rc = hscant_send(dev, &frames[sent], NULL);
            if (rc != HSCANT_OK) {
                if (submitted) *submitted = sent;
                return rc;
            }
            sent++;
        }
    }
    if (submitted) *submitted = sent;
    return HSCANT_OK;
}

int hscant_recv(hscant_device_t *dev, hscant_frame_t *frame, int timeout_ms)
{
    if (!dev || !frame) return HSCANT_ERR_INVALID;
    DWORD start = GetTickCount();
    for (;;) {
        EnterCriticalSection(&dev->lock);
        for (int ch = 0; ch < dev->channel_count; ch++) {
            rx_queue_t *q = &dev->queues[ch];
            if (q->count > 0) {
                *frame = q->frames[q->head];
                q->head = (q->head + 1) % RX_QUEUE_SIZE;
                q->count--;
                LeaveCriticalSection(&dev->lock);
                return HSCANT_OK;
            }
        }
        LeaveCriticalSection(&dev->lock);
        if (timeout_ms == 0) return HSCANT_ERR_TIMEOUT;
        DWORD elapsed = GetTickCount() - start;
        if (timeout_ms > 0 && elapsed >= (DWORD)timeout_ms) return HSCANT_ERR_TIMEOUT;
        DWORD wait = 100;
        if (timeout_ms > 0 && (DWORD)timeout_ms - elapsed < wait) wait = (DWORD)timeout_ms - elapsed;
        WaitForSingleObject(dev->rx_event, wait);
    }
}

int hscant_set_termination(hscant_device_t *dev, int channel, int enable)
{
    if (!dev || !dev->opened) return HSCANT_ERR_INVALID;
    if (channel < 0 || channel >= dev->channel_count) return HSCANT_ERR_INVALID;
    if (!(dev->features & FEATURE_TERMINATION)) return HSCANT_ERR_UNSUPPORTED;
    uint32_t state = enable ? 1u : 0u;
    usb_iface_t *usb = &dev->usb[dev->mode == HSCANT_MODE_4IF ? channel : 0];
    return ctrl_out(usb->iface, usb->interface_number, BREQ_SET_TERMINATION, (USHORT)channel, &state, sizeof(state));
}

int hscant_get_termination(hscant_device_t *dev, int channel, int *enabled)
{
    if (!dev || !dev->opened || !enabled) return HSCANT_ERR_INVALID;
    if (channel < 0 || channel >= dev->channel_count) return HSCANT_ERR_INVALID;
    if (!(dev->features & FEATURE_TERMINATION)) return HSCANT_ERR_UNSUPPORTED;
    uint32_t state = 0;
    usb_iface_t *usb = &dev->usb[dev->mode == HSCANT_MODE_4IF ? channel : 0];
    int rc = ctrl_in(usb->iface, usb->interface_number, BREQ_GET_TERMINATION, (USHORT)channel, &state, sizeof(state));
    if (rc == HSCANT_OK) *enabled = state != 0 ? 1 : 0;
    return rc;
}

void hscant_channel_config_default(hscant_channel_config_t *config)
{
    if (!config) return;
    memset(config, 0, sizeof(*config));
    config->bitrate = 500000;
    config->termination = -1;
}

void hscant_frame_init(hscant_frame_t *frame, uint32_t can_id, const void *data, size_t length, uint8_t flags)
{
    if (!frame) return;
    memset(frame, 0, sizeof(*frame));
    frame->can_id = can_id;
    frame->flags = flags;
    if (can_id > 0x7FFu) frame->flags |= HSCANT_FLAG_EXT;
    frame->echo_id = 0xFFFFFFFFu;
    if (length > HSCANT_MAX_DATA) length = HSCANT_MAX_DATA;
    if (data && length) memcpy(frame->data, data, length);
    frame->length = (uint8_t)length;
    int fd = (flags & HSCANT_FLAG_FD) != 0;
    int dlc = len_to_dlc((int)length, fd);
    frame->dlc = dlc >= 0 ? (uint8_t)dlc : 0;
}

const char *hscant_strerror(int error)
{
    switch (error) {
    case HSCANT_OK: return "ok";
    case HSCANT_ERR_INVALID: return "invalid argument";
    case HSCANT_ERR_NOT_FOUND: return "device not found";
    case HSCANT_ERR_BUSY: return "device busy";
    case HSCANT_ERR_IO: return "USB I/O error";
    case HSCANT_ERR_TIMEOUT: return "timeout";
    case HSCANT_ERR_UNSUPPORTED: return "unsupported";
    case HSCANT_ERR_NO_MEMORY: return "out of memory";
    default: return "unknown error";
    }
}

/*
 * pkstream - serve a PetKit camera box's live video on the LAN.
 *
 *   GET /main.flv   H.264 1056x1056        add ?audio=1 for AAC sound
 *   GET /sub.flv    H.264  528x528
 *
 * Replaces the firmware's own `tserver`, which serves the same two URLs but
 * leaks on every connection: it maps the video buffer again and drops the
 * previous frame copy (30-40 KB) without freeing either. On a Purobot Ultra
 * with 68 MB of RAM a recorder that reconnects once a minute used up the free
 * memory in hours, after which the box rebooted.
 *
 * WHERE THE VIDEO COMES FROM. The firmware's `media` process keeps the last
 * ~14 s of everything it encodes in a 2 MB ring in shared memory, viewers or
 * not (mediabuffer.c; layout read from firmware 951 and checked against a copy
 * of a live box's buffer). This program only looks: the buffer is mapped
 * READ-ONLY and its mutex is never taken, so nothing here can stall or corrupt
 * the firmware's camera. The price is two rules, both in `intact()` and
 * `next_frame()`: a frame counts as finished only once a newer one exists, and
 * a copy is thrown away if the writer has come near it in the meantime.
 *
 * WHEN THE LAYOUT IS NOT THE ONE WE KNOW (another firmware), the frame numbers
 * do not chain up. It then runs `tserver` as its child instead, so the worst
 * case is the behaviour without this program.
 *
 * THE WATCHDOG. It is bind-mounted over /app/bin/agora and never resets agora's
 * counter in the shared settings block, so once a minute the firmware watchdog
 * runs `killall agora` and starts a second copy. SIGTERM is therefore ignored,
 * and a second copy leaves when it finds the port taken. tserver behaves the
 * same way.
 *
 *   pkstream --check     exit 0: this binary runs on this CPU
 *   pkstream --port N    listen on N instead of 80
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE /* accept4 */
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <mqueue.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* Overridable so the test harness can run it off the box. */
#ifndef SHM_PATH
#define SHM_PATH "/dev/shm/media_buffer_frame_buf"
#endif
#ifndef MEDIA_QUEUE
#define MEDIA_QUEUE "/msg_dispatch_1" /* DISPATCH_RECEIVER_MEDIA = 1 */
#endif
#ifndef TSERVER
#define TSERVER "/app/bin/tserver"
#endif

/* --- the firmware's buffer ------------------------------------------------ */

#define RING 0x200000u
#define DATA_OFF 0x3e8u
#define SHM_BYTES (DATA_OFF + RING)
/* 32-bit words of the header; 0x00-0x17 is a pthread mutex we leave alone. */
enum { LAST = 0x18 / 4, OLDEST = 0x1c / 4, USED = 0x20 / 4, HEAD = 0x24 / 4 };

/* Each frame: this header, unaligned, then `len` bytes; both may wrap. */
#define FRAME_HDR 0x31u
#define F_NUM 0x00   /* u32, +1 per frame of any kind */
#define F_LEN 0x04   /* u32 */
#define F_TIME 0x10  /* u64, microseconds */
#define F_TYPE 0x18  /* u8, 1 = key frame */
#define F_MEDIA 0x1a /* u16, one of the masks below */
enum { M_AUDIO = 1, M_MAIN = 4, M_SUB = 8 };

/* How far a copy must stay from the oldest frame once the ring is full, so
 * that a write we have not seen yet cannot have reached it. */
#define MARGIN_FRAMES 128
#define MARGIN_BYTES (128u * 1024)

/* --- limits --------------------------------------------------------------- */

#define MAX_CLIENTS 4
#define MAX_FRAME (512u * 1024)
#define SNDBUF (256 * 1024)
#define TICK_MS 20
#define REQUEST_MS 5000    /* to send the HTTP request */
#define FIRST_FRAME_MS 10000
#define KEY_RETRY_MS 2000
#define STALL_MS 15000     /* a viewer that takes no data this long is gone */
#define BAD_LAYOUT_MS 5000

struct cursor { uint32_t num, pos; };

struct client {
    int fd;
    int streaming, head_sent, started, sound_set;
    uint16_t want;
    struct cursor at;          /* next frame to look at; num 0 = not placed */
    uint64_t t0, since, last_io, key_asked;
    uint8_t *out;
    uint32_t cap, len, off;
    uint8_t params[256];       /* SPS+PPS last announced to this viewer */
    uint32_t params_len;
    char req[1024];
    uint32_t req_len;
};

static struct client clients[MAX_CLIENTS];
static const uint8_t *shm;
static ino_t shm_ino;
static uint64_t shm_checked, bad_since;
static struct cursor live;     /* the newest frame, as of the last look */
static uint8_t *frame;
static uint32_t frame_cap;

static uint64_t now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static uint32_t word(int i) { return __atomic_load_n((const uint32_t *)shm + i, __ATOMIC_ACQUIRE); }
static uint32_t rd32(const uint8_t *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static uint16_t rd16(const uint8_t *p) { uint16_t v; memcpy(&v, p, 2); return v; }
static uint64_t rd64(const uint8_t *p) { uint64_t v; memcpy(&v, p, 8); return v; }

static void ring_copy(uint8_t *dst, uint32_t pos, uint32_t n)
{
    pos &= RING - 1;
    uint32_t a = RING - pos < n ? RING - pos : n;
    memcpy(dst, shm + DATA_OFF + pos, a);
    memcpy(dst + a, shm + DATA_OFF, n - a);
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
}

/* Whether what was just copied from `c` cannot have been overwritten. */
static int intact(struct cursor c)
{
    int32_t ahead = (int32_t)(c.num - word(OLDEST));
    if (ahead < 0) return 0;
    if (word(USED) < RING - MAX_FRAME) return 1; /* nothing is being dropped yet */
    return ahead >= MARGIN_FRAMES && ((c.pos - word(HEAD)) & (RING - 1)) >= MARGIN_BYTES;
}

/* Map the buffer once, and again only if the camera process recreated it. */
static int attach(uint64_t now)
{
    if (shm && now - shm_checked < 1000) return 0;
    struct stat st;
    if (stat(SHM_PATH, &st) || st.st_size < (off_t)SHM_BYTES) return shm ? 0 : -1;
    shm_checked = now;
    if (shm && st.st_ino == shm_ino) return 0;
    int fd = open(SHM_PATH, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return shm ? 0 : -1;
    void *m = mmap(0, SHM_BYTES, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (m == MAP_FAILED) return shm ? 0 : -1;
    if (shm) munmap((void *)shm, SHM_BYTES);
    shm = m;
    shm_ino = st.st_ino;
    live.num = 0;
    for (int i = 0; i < MAX_CLIENTS; i++) clients[i].at.num = 0, clients[i].started = 0;
    return 0;
}

/* Follow the frame numbers from `c` to the newest frame. -1: they do not chain. */
static int walk(struct cursor *c)
{
    uint8_t h[FRAME_HDR];
    uint32_t last = word(LAST);
    while (c->num != last) {
        if ((int32_t)(last - c->num) < 0) return -1;
        ring_copy(h, c->pos, FRAME_HDR);
        uint32_t n = rd32(h + F_LEN);
        if (rd32(h + F_NUM) != c->num || n > RING - FRAME_HDR) return -1;
        c->num++;
        c->pos = (c->pos + FRAME_HDR + n) & (RING - 1);
    }
    return 0;
}

/* Bring `live` up to date. 0 placed, 1 no video yet, -1 not a buffer we know. */
static int find_live(void)
{
    if (word(USED) == 0 || word(LAST) == 0) return 1;
    if (live.num && intact(live) && walk(&live) == 0) return 0;
    /* From the oldest frame. The writer is dropping frames right there, so a
     * first look can lose the race; a few more cannot, unless it is not ours. */
    for (int i = 0; i < 10; i++) {
        live.num = word(OLDEST);
        live.pos = word(HEAD) & (RING - 1);
        if (word(OLDEST) == live.num && walk(&live) == 0) return 0;
    }
    live.num = 0;
    return -1;
}

/* Ask the encoder for a key frame now rather than in up to 4 s. */
static void ask_key_frame(uint16_t mask)
{
    uint8_t m[8] = {1, 0, 1, 0, (uint8_t)mask, 0, 0, 0}; /* u16 id, u16 src, u32 mask */
    mqd_t q = mq_open(MEDIA_QUEUE, O_WRONLY | O_NONBLOCK);
    if (q == (mqd_t)-1) return;
    mq_send(q, (const char *)m, sizeof m, 0);
    mq_close(q);
}

/* Copy this viewer's next wanted frame into `frame`. 1 got one, 0 none yet. */
static int next_frame(struct client *c, uint8_t *h, uint32_t *size)
{
    if (!c->at.num) {
        if (find_live()) return 0;
        c->at = live;
        c->started = 0;
    }
    for (;;) {
        /* The writer counts a frame before it writes it, so only frames older
         * than the newest are known to be complete. */
        int32_t behind = (int32_t)(word(LAST) - c->at.num);
        if (behind == 0) return 0;
        if (behind < 0) break;
        ring_copy(h, c->at.pos, FRAME_HDR);
        uint32_t n = rd32(h + F_LEN);
        if (!intact(c->at) || rd32(h + F_NUM) != c->at.num || n > RING - FRAME_HDR) break;
        struct cursor here = c->at;
        uint16_t media = rd16(h + F_MEDIA);
        c->at.num++;
        c->at.pos = (here.pos + FRAME_HDR + n) & (RING - 1);
        if (!(media & c->want) || n == 0 || n > MAX_FRAME) continue;
        if (!c->started && (media == M_AUDIO || h[F_TYPE] != 1)) continue;
        if (n > frame_cap) {
            uint8_t *p = realloc(frame, n);
            if (!p) continue;
            frame = p;
            frame_cap = n;
        }
        ring_copy(frame, here.pos + FRAME_HDR, n);
        if (!intact(here)) break;
        *size = n;
        return 1;
    }
    /* Overtaken by the writer, or the buffer was reset: start again at the
     * newest key frame. */
    c->at.num = 0;
    c->started = 0;
    return 0;
}

/* --- FLV ------------------------------------------------------------------ */

static void be(uint8_t *p, uint32_t v, int n)
{
    while (n--) { p[n] = (uint8_t)v; v >>= 8; }
}

static uint8_t *tag_open(struct client *c, int type, uint32_t ms)
{
    uint8_t *t = c->out + c->len;
    t[0] = (uint8_t)type;
    be(t + 4, ms & 0xffffff, 3);
    t[7] = (uint8_t)(ms >> 24);
    be(t + 8, 0, 3);
    return t + 11;
}

static void tag_close(struct client *c, uint8_t *end)
{
    uint8_t *t = c->out + c->len;
    uint32_t n = (uint32_t)(end - t) - 11;
    be(t + 1, n, 3);
    be(end, n + 11, 4);
    c->len = (uint32_t)(end + 4 - c->out);
}

/* The next NAL unit at or after *p; its length, or 0 at the end. */
static uint32_t next_nal(const uint8_t **p, const uint8_t *end)
{
    const uint8_t *s = *p, *e;
    while (end - s >= 3 && !(s[0] == 0 && s[1] == 0 && s[2] == 1)) s++;
    if (end - s <= 3) return 0;
    s += 3;
    for (e = s; end - e >= 3 && !(e[0] == 0 && e[1] == 0 && e[2] <= 1); e++) ;
    if (end - e < 3) e = end;
    *p = s;
    return (uint32_t)(e - s);
}

/* AVCDecoderConfigurationRecord, when the stream's parameters are new. */
static void put_params(struct client *c, const uint8_t *f, uint32_t n, uint32_t ms)
{
    const uint8_t *p = f, *end = f + n, *sps = 0, *pps = 0;
    uint32_t k, sn = 0, pn = 0;
    while (!(sps && pps) && p < end && (k = next_nal(&p, end))) {
        if ((*p & 31) == 7) sps = p, sn = k;
        if ((*p & 31) == 8) pps = p, pn = k;
        p += k;
    }
    if (!sps || !pps || sn < 4 || sn + pn > sizeof c->params) return;
    if (c->params_len == sn + pn && !memcmp(c->params, sps, sn) && !memcmp(c->params + sn, pps, pn))
        return;
    memcpy(c->params, sps, sn);
    memcpy(c->params + sn, pps, pn);
    c->params_len = sn + pn;
    uint8_t *o = tag_open(c, 9, ms);
    memcpy(o, "\x17\0\0\0\0\1", 6);
    memcpy(o + 6, sps + 1, 3);
    o[9] = 0xff;                       /* 4-byte NAL lengths */
    o[10] = 0xe1;                      /* one SPS */
    be(o + 11, sn, 2);
    memcpy(o + 13, sps, sn);
    o += 13 + sn;
    o[0] = 1;                          /* one PPS */
    be(o + 1, pn, 2);
    memcpy(o + 3, pps, pn);
    tag_close(c, o + 3 + pn);
}

static void put_video(struct client *c, const uint8_t *f, uint32_t n, int key, uint32_t ms)
{
    const uint8_t *p = f, *end = f + n;
    uint32_t k;
    if (key) put_params(c, f, n, ms);
    uint8_t *o = tag_open(c, 9, ms);
    memcpy(o, key ? "\x17\1\0\0\0" : "\x27\1\0\0\0", 5);
    o += 5;
    while (p < end && (k = next_nal(&p, end))) {
        if ((*p & 31) != 9) {          /* all but access unit delimiters */
            be(o, k, 4);
            memcpy(o + 4, p, k);
            o += 4 + k;
        }
        p += k;
    }
    tag_close(c, o);
}

static void put_audio(struct client *c, const uint8_t *f, uint32_t n, uint32_t ms)
{
    if (n < 10 || f[0] != 0xff || (f[1] & 0xf0) != 0xf0) return; /* not ADTS */
    uint32_t h = f[1] & 1 ? 7 : 9;
    uint8_t *o;
    if (!c->sound_set) {               /* AudioSpecificConfig, from the ADTS header */
        uint32_t object = (f[2] >> 6) + 1u, rate = (f[2] >> 2) & 15;
        uint32_t channels = (f[2] & 1u) << 2 | f[3] >> 6;
        o = tag_open(c, 8, ms);
        o[0] = 0xaf;
        o[1] = 0;
        be(o + 2, object << 11 | rate << 7 | channels << 3, 2);
        tag_close(c, o + 4);
        c->sound_set = 1;
    }
    o = tag_open(c, 8, ms);
    o[0] = 0xaf;
    o[1] = 1;
    memcpy(o + 2, f + h, n - h);
    tag_close(c, o + 2 + n - h);
}

/* --- viewers -------------------------------------------------------------- */

static void drop(struct client *c)
{
    close(c->fd);
    free(c->out);
    memset(c, 0, sizeof *c);
    c->fd = -1;
}

static int room(struct client *c, uint32_t n)
{
    if (c->cap >= n) return 0;
    uint8_t *p = realloc(c->out, n);
    if (!p) return -1;
    c->out = p;
    c->cap = n;
    return 0;
}

/* The answer goes out with the first picture, never before it: a client that
 * gets an FLV header can rely on there being video. */
static void put_head(struct client *c)
{
    static const char http[] = "HTTP/1.1 200 OK\r\nContent-Type: video/x-flv\r\n"
                               "Cache-Control: no-store\r\nConnection: close\r\n\r\n";
    memcpy(c->out, http, sizeof http - 1);
    memcpy(c->out + sizeof http - 1, "FLV\1\0\0\0\0\11\0\0\0\0", 13);
    c->out[sizeof http - 1 + 4] = c->want & M_AUDIO ? 5 : 1;
    c->len = sizeof http - 1 + 13;
    c->head_sent = 1;
}

/* Put the next frame in the (empty) output buffer. 1 did, 0 nothing to send. */
static int fill(struct client *c, uint64_t now)
{
    uint8_t h[FRAME_HDR];
    uint32_t n;
    c->len = c->off = 0;
    if (attach(now)) return 0;
    if (!c->started && now - c->key_asked >= KEY_RETRY_MS) {
        c->key_asked = now;
        ask_key_frame(c->want);
    }
    if (!next_frame(c, h, &n)) return 0;
    /* A 3-byte start code grows to a 4-byte length: at worst n/4 more. */
    if (room(c, n + n / 3 + 1024)) return 0;
    if (!c->head_sent) put_head(c);
    uint64_t us = rd64(h + F_TIME);
    if (!c->t0) c->t0 = us;
    uint32_t ms = us > c->t0 ? (uint32_t)((us - c->t0) / 1000) : 0;
    if (rd16(h + F_MEDIA) == M_AUDIO) {
        put_audio(c, frame, n, ms);
    } else {
        c->started = 1;
        put_video(c, frame, n, h[F_TYPE] == 1, ms);
    }
    return 1;
}

/* 1 all sent, 0 the viewer's connection is full, -1 gone. */
static int flush(struct client *c, uint64_t now)
{
    while (c->off < c->len) {
        ssize_t n = send(c->fd, c->out + c->off, c->len - c->off, MSG_NOSIGNAL);
        if (n < 0) return errno == EAGAIN || errno == EINTR ? 0 : -1;
        c->off += (uint32_t)n;
        c->last_io = now;
    }
    return 1;
}

static int refuse(struct client *c)
{
    static const char no[] = "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
    send(c->fd, no, sizeof no - 1, MSG_NOSIGNAL);
    return -1;
}

/* Read the request, then only notice the viewer hanging up. -1: close it. */
static int on_readable(struct client *c, uint64_t now)
{
    char junk[256];
    char *to = c->streaming ? junk : c->req + c->req_len;
    size_t space = c->streaming ? sizeof junk : sizeof c->req - 1 - c->req_len;
    ssize_t n = recv(c->fd, to, space, 0);
    if (n < 0) return errno == EAGAIN || errno == EINTR ? 0 : -1;
    if (n == 0) return -1;
    if (c->streaming) return 0;
    c->req_len += (uint32_t)n;
    c->req[c->req_len] = 0;
    if (!strstr(c->req, "\r\n\r\n")) return c->req_len == sizeof c->req - 1 ? -1 : 0;
    *strstr(c->req, "\r\n") = 0;
    if (strncmp(c->req, "GET ", 4)) return refuse(c);
    if (strstr(c->req, "main.flv")) c->want = M_MAIN;
    else if (strstr(c->req, "sub.flv")) c->want = M_SUB;
    else return refuse(c);
    if (strstr(c->req, "audio=1")) c->want |= M_AUDIO;
    c->streaming = 1;
    c->since = c->last_io = now;
    return 0;
}

static void serve(struct client *c, short revents, uint64_t now)
{
    if (revents & (POLLIN | POLLHUP | POLLERR) && on_readable(c, now)) { drop(c); return; }
    int r = 0;
    if (c->streaming)
        do r = flush(c, now); while (r == 1 && fill(c, now));
    uint64_t limit = !c->streaming ? REQUEST_MS : !c->head_sent ? FIRST_FRAME_MS : STALL_MS;
    if (r < 0 || now - (c->head_sent ? c->last_io : c->since) > limit) drop(c);
}

static void welcome(int listener, uint64_t now)
{
    int fd = accept4(listener, 0, 0, SOCK_NONBLOCK | SOCK_CLOEXEC), one = 1, buf = SNDBUF;
    if (fd < 0) return;
    for (int i = 0; i < MAX_CLIENTS; i++) {
        struct client *c = &clients[i];
        if (c->fd >= 0) continue;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buf, sizeof buf);
        c->fd = fd;
        c->since = c->last_io = now;
        return;
    }
    close(fd);
}

/* --- running -------------------------------------------------------------- */

/* Not a buffer we can read: let the firmware's own server have the port. We
 * stay as its parent, because the watchdog looks for a process whose
 * executable is /app/bin/agora. */
static int run_tserver(int listener)
{
    fprintf(stderr, "pkstream: unknown video buffer, starting %s\n", TSERVER);
    for (int i = 0; i < MAX_CLIENTS; i++)
        if (clients[i].fd >= 0) drop(&clients[i]);
    close(listener);
    pid_t pid = fork();
    if (pid == 0) {
        prctl(PR_SET_PDEATHSIG, SIGKILL);
        signal(SIGPIPE, SIG_DFL);
        execl(TSERVER, TSERVER, (char *)0);
        _exit(127);
    }
    while (pid > 0 && waitpid(pid, 0, 0) < 0 && errno == EINTR) ;
    return 1;
}

static int listen_on(int port)
{
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0), one = 1;
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons((uint16_t)port)};
    if (fd < 0) return -1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (bind(fd, (struct sockaddr *)&a, sizeof a) || listen(fd, 8)) return -1;
    return fd;
}

int main(int argc, char **argv)
{
    int port = 80, known = 0;
    if (argc == 2 && !strcmp(argv[1], "--check")) return 0;
    if (argc == 3 && !strcmp(argv[1], "--port")) port = atoi(argv[2]);
    else if (argc != 1) { fprintf(stderr, "usage: %s [--check | --port N]\n", argv[0]); return 2; }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, SIG_IGN); /* the watchdog's minutely `killall agora` */
    for (int i = 0; i < MAX_CLIENTS; i++) clients[i].fd = -1;
    int listener = listen_on(port);
    if (listener < 0) { fprintf(stderr, "pkstream: port %d: %s\n", port, strerror(errno)); return 1; }

    for (;;) {
        struct pollfd p[MAX_CLIENTS + 1] = {{.fd = listener, .events = POLLIN}};
        int busy = 0;
        for (int i = 0; i < MAX_CLIENTS; i++) {
            p[i + 1].fd = clients[i].fd;
            p[i + 1].events = (short)(POLLIN | (clients[i].off < clients[i].len ? POLLOUT : 0));
            busy |= clients[i].fd >= 0;
        }
        /* Nobody watching and the buffer known: sleep until somebody calls. */
        poll(p, MAX_CLIENTS + 1, busy ? TICK_MS : known ? -1 : 500);
        uint64_t now = now_ms();

        if ((busy || !known) && !attach(now)) {
            int r = find_live();
            if (r == 0) known = 1;
            if (r >= 0) bad_since = 0;
            else if (!bad_since) bad_since = now;
            else if (now - bad_since > BAD_LAYOUT_MS) return run_tserver(listener);
        }
        for (int i = 0; i < MAX_CLIENTS; i++)
            if (p[i + 1].fd >= 0) serve(&clients[i], p[i + 1].revents, now);
        if (p[0].revents & POLLIN) welcome(listener, now);
    }
}

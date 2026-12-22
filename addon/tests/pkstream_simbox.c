/*
 * Stands in for the firmware's `media` process in test_pkstream.py: writes a
 * shared video buffer the way firmware 951's mbuffer_write_frame does, in the
 * same order (count the frame, header, tail, data, tail, used).
 *
 *   simbox <file> <mode> <speed>
 *     normal   camera-like: 25 fps main + sub, sound, a key frame every 4 s
 *              and whenever one is asked for on the queue MEDIA_QUEUE
 *     garbled  a buffer whose frame numbers do not chain up
 *     reset    like normal, but emptied and numbered from 1 again every 3 s
 *   speed multiplies the frame rate.
 *
 * Every picture is one NAL unit: type byte, its frame number as 8 hex digits,
 * then one letter that depends on the number, repeated. A reader can tell a
 * torn copy from a whole one.
 */
#include <fcntl.h>
#include <mqueue.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define RING 0x200000u
#define HDR 0x31u
enum { LAST = 6, OLDEST = 7, USED = 8, HEAD = 9, TAIL = 10 };

static uint8_t *m;
static uint32_t *w;

static void put(const uint8_t *s, uint32_t n)
{
    uint32_t pos = w[TAIL], a = RING - pos < n ? RING - pos : n;
    memcpy(m + 0x3e8 + pos, s, a);
    memcpy(m + 0x3e8, s + a, n - a);
    __atomic_store_n(&w[TAIL], (pos + n) & (RING - 1), __ATOMIC_RELEASE);
}

static uint32_t byte_at(uint32_t pos) { return m[0x3e8 + (pos & (RING - 1))]; }

static void frame(int media, int key, uint32_t size, uint64_t us, int garbled)
{
    static uint8_t b[70000];
    uint8_t h[HDR] = {0};
    uint32_t n = 0, num;
    while (w[USED] + HDR + size + 64 > RING) {
        uint32_t p = w[HEAD] + 4;
        uint32_t len = byte_at(p) | byte_at(p + 1) << 8 | byte_at(p + 2) << 16 | byte_at(p + 3) << 24;
        w[USED] -= len + HDR;
        w[HEAD] = (w[HEAD] + len + HDR) & (RING - 1);
        __atomic_store_n(&w[OLDEST], w[OLDEST] + 1, __ATOMIC_RELEASE);
    }
    num = w[LAST] + 1;
    __atomic_store_n(&w[LAST], num, __ATOMIC_RELEASE);
    if (!w[USED]) w[OLDEST] = num;
    if (media == 1) {
        static const uint8_t adts[] = {0xff, 0xf1, 0x60, 0x40, 0x01, 0xbf, 0xfc, 1, 0x40, 0x22, 0x80, 0xa3, 7};
        memcpy(b, adts, n = sizeof adts);
    } else {
        if (key) { /* start code, SPS, start code, PPS: the real box's, main and sub */
            static const uint8_t sps_main[] = {0, 0, 0, 1, 0x27, 0x64, 0, 0x33, 0xad, 0, 0xce, 0x80, 0x42, 2, 0x16, 0x9a, 0x80};
            static const uint8_t sps_sub[] = {0, 0, 0, 1, 0x27, 0x64, 0, 0x33, 0xad, 0, 0xce, 0x80, 0x84, 0x10, 0xe9, 0xa8, 0x80};
            static const uint8_t pps[] = {0, 0, 0, 1, 0x28, 0xee, 0x3c, 0xb0};
            memcpy(b, media == 4 ? sps_main : sps_sub, n = sizeof sps_main);
            memcpy(b + n, pps, sizeof pps);
            n += sizeof pps;
        }
        n += (uint32_t)sprintf((char *)b + n, "%c%c%c%c%c%08x", 0, 0, 0, 1, key ? 0x65 : 0x41, num);
        memset(b + n, 'a' + num % 26, size - n);
        n = size;
    }
    uint32_t claimed = garbled ? num * 7 + 3 : num;
    memcpy(h, &claimed, 4);
    memcpy(h + 4, &n, 4);
    memcpy(h + 0x10, &us, 8);
    h[0x18] = media == 1 ? 0 : key ? 1 : 2;
    h[0x1a] = (uint8_t)media;
    put(h, HDR);
    put(b, n);
    __atomic_store_n(&w[USED], w[USED] + HDR + n, __ATOMIC_RELEASE);
}

int main(int argc, char **argv)
{
    if (argc != 4) return 2;
    int garbled = !strcmp(argv[2], "garbled"), reset = !strcmp(argv[2], "reset"), speed = atoi(argv[3]);
    unlink(argv[1]);
    int fd = open(argv[1], O_RDWR | O_CREAT | O_EXCL, 0644);
    if (fd < 0 || ftruncate(fd, 0x3e8 + RING)) { perror(argv[1]); return 1; }
    m = mmap(0, 0x3e8 + RING, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    w = (uint32_t *)m;
    struct mq_attr attr = {.mq_maxmsg = 8, .mq_msgsize = 544};
    mq_unlink(MEDIA_QUEUE);
    mqd_t queue = mq_open(MEDIA_QUEUE, O_RDONLY | O_CREAT | O_NONBLOCK, 0644, &attr);
    if (queue == (mqd_t)-1) { perror(MEDIA_QUEUE); return 1; }
    printf("ready\n");
    fflush(stdout);
    struct timespec start, t;
    clock_gettime(CLOCK_MONOTONIC, &start);
    for (uint64_t i = 0;; i++) { /* one step is 40 ms of camera time */
        uint64_t us = 1000000 + i * 40000, due = i * 40000 / (uint32_t)speed;
        for (;;) {
            clock_gettime(CLOCK_MONOTONIC, &t);
            uint64_t gone = (uint64_t)((t.tv_sec - start.tv_sec) * 1000000LL + (t.tv_nsec - start.tv_nsec) / 1000);
            if (gone >= due) break;
            usleep(due - gone > 2000 ? 2000 : (useconds_t)(due - gone));
        }
        if (reset && i && i % 75 == 0) memset(&w[LAST], 0, 20);
        int key = i % 100 == 0, sub_key = key;
        uint8_t ask[544];
        while (mq_receive(queue, (char *)ask, sizeof ask, 0) == 8)
            if (ask[0] == 1 && ask[1] == 0) key |= ask[4] & 4, sub_key |= ask[4] & 8;
        frame(4, key, key ? 30700 : 1500 + (uint32_t)(i * 37 % 500), us, garbled);
        frame(8, sub_key, sub_key ? 29900 : 1000 + (uint32_t)(i * 91 % 4000), us + 20, garbled);
        if (i % 5 < 2) frame(1, 0, 0, us + 40, garbled);
    }
}

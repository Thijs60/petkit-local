/*
 * pkptz - move a PetKit Purobot Ultra (T6) camera from a shell on the box.
 *
 * The PetKit app pans the camera over Agora RTM:
 *   {"cmd":"ptz_ctrl","payload":{"ptz_dir":<+1|-1>,"type":<0|1|2>}}
 * and the firmware's `agora` process forwards that to `ctrl` as msgdispatch
 * message 0x1004 on ctrl's POSIX message queue, /msg_dispatch_2. With the
 * Local Camera Streaming patch, `agora` is replaced by `tserver`, which has
 * no such handler, so this sends the very same message itself. `ctrl` then
 * applies its own checks (motor idle, camera enabled, privacy/home mode off)
 * and limits, exactly as it does for the app.
 *
 * Read from firmware 951 (`agora` __on_rtm_data, `ctrl`
 * dispatch_handler_pk_motor_ptz_ctrl); see addon/tools/pkptz/README.md.
 *
 *   type 0: small step (70 motor steps, about 5 degrees)
 *   type 1: large step (500 motor steps, about 36 degrees)
 *   type 2: turn the camera around (180 degrees)
 *   dir:    +1 or -1
 *
 * The third word is the RTM user id of the app user driving the camera;
 * ctrl accepts a move only from the current owner or when nobody owns it,
 * and 0 is nobody.
 *
 * Exit status: 0 sent, 1 bad arguments, 2 ctrl's queue not found, 3 send failed.
 */
#include <errno.h>
#include <fcntl.h>
#include <mqueue.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CTRL_QUEUE "/msg_dispatch_2" /* DISPATCH_RECEIVER_CTRL = 2 */
#define MSG_PTZ_CTRL 0x1004
#define SRC_AGORA 7 /* the sender ctrl would see from the app; only logged */

static int parse(const char *s, long *out)
{
    char *end;
    errno = 0;
    *out = strtol(s, &end, 10);
    return errno == 0 && end != s && *end == '\0';
}

int main(int argc, char **argv)
{
    long type, dir;
    if (argc != 3 || !parse(argv[1], &type) || !parse(argv[2], &dir)
        || type < 0 || type > 2 || (dir != 1 && dir != -1)) {
        fprintf(stderr, "usage: %s <type 0|1|2> <dir 1|-1>\n", argv[0]);
        return 1;
    }

    /* [u16 msg_id][u16 src][i32 type][i32 ptz_dir][i32 0], little-endian,
     * which is this CPU's own byte order. */
    unsigned char frame[16];
    uint16_t id = MSG_PTZ_CTRL, src = SRC_AGORA;
    int32_t body[3] = {(int32_t)type, (int32_t)dir, 0};
    memcpy(frame, &id, 2);
    memcpy(frame + 2, &src, 2);
    memcpy(frame + 4, body, sizeof body);

    mqd_t mq = mq_open(CTRL_QUEUE, O_WRONLY | O_NONBLOCK);
    if (mq == (mqd_t)-1) {
        fprintf(stderr, "pkptz: %s: %s\n", CTRL_QUEUE, strerror(errno));
        return 2;
    }
    if (mq_send(mq, (const char *)frame, sizeof frame, 0) != 0) {
        fprintf(stderr, "pkptz: send: %s\n", strerror(errno));
        mq_close(mq);
        return 3;
    }
    mq_close(mq);
    printf("pkptz: sent type=%ld dir=%ld\n", type, dir);
    return 0;
}

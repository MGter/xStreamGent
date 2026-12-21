#include <stdbool.h>
#include <stddef.h>

#define RB_CAPACITY 8

typedef struct {
    int items[RB_CAPACITY];
    size_t head;  /* 下一次写入的位置 */
    size_t tail;  /* 下一次读取的位置 */
    size_t count;
} ring_buffer;

void rb_init(ring_buffer *rb) {
    rb->head = rb->tail = rb->count = 0;
}

static size_t rb_next(size_t index) {
    return (index + 1) % RB_CAPACITY;
}

/* 写入一个元素；返回 true 表示有旧数据被挤掉。 */
bool rb_push(ring_buffer *rb, int value) {
    bool dropped = false;
    if (rb->count == RB_CAPACITY) {
        rb->tail = rb_next(rb->tail);
        rb->count--;
        dropped = true;
    }
    rb->items[rb->head] = value;
    rb->head = rb_next(rb->head);
    rb->count++;
    return dropped;
}

bool rb_pop(ring_buffer *rb, int *out) {
    if (rb->count == 0) {
        return false;
    }
    *out = rb->items[rb->tail];
    rb->tail = rb_next(rb->tail);
    rb->count--;
    return true;
}

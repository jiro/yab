// rlspy (light): copied from the early-exit investigation's rlspy.c for the
// fork check. Injected with DYLD_INSERT_LIBRARIES into swiftpm-testing-helper,
// it logs every CFRunLoopStop on the main run loop (thread, nesting depth of
// the main thread's run loops, the stack, and the stack that queued the block
// it ran in), how the outermost CFRunLoopRun on the main thread returned, and
// every exit(). Unlike the original, a block queued on main keeps only the
// raw return addresses; they are turned into symbols only when that block
// stops the main run loop, so the run is not slowed by symbolizing every
// queued block. Output: $RLSPY_OUT.<pid> (one file per process).
#include <CoreFoundation/CoreFoundation.h>
#include <execinfo.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <unistd.h>
#include <fcntl.h>
#include <dlfcn.h>
#include <Block.h>
#include <mach-o/dyld.h>

#define INTERPOSE(rep, orig) \
  __attribute__((used)) static struct { const void *r; const void *o; } \
  _interpose_##orig __attribute__((section("__DATA,__interpose"))) = { (const void *)rep, (const void *)orig };

static int out_fd = -1;
static _Atomic int main_depth = 0;   // nested run loop invocations on the main thread
static _Atomic long stops = 0;

static double now(void) { struct timeval tv; gettimeofday(&tv, NULL); return tv.tv_sec + tv.tv_usec / 1e6; }

__attribute__((constructor)) static void init(void) {
  const char *base = getenv("RLSPY_OUT");
  if (!base) return;
  char path[1024]; snprintf(path, sizeof path, "%s.%d", base, getpid());
  out_fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0644);
  dprintf(out_fd, "%.3f INIT pid=%d prog=%s\n", now(), getpid(), getprogname());
}

static void stack(const char *what) {
  if (out_fd < 0) return;
  char name[128] = ""; pthread_getname_np(pthread_self(), name, sizeof name);
  dprintf(out_fd, "%.3f %s main=%d depth=%d thread=%p name=%s\n", now(), what, pthread_main_np(),
          atomic_load(&main_depth), (void *)pthread_self(), name);
  void *frames[64]; int n = backtrace(frames, 64);
  backtrace_symbols_fd(frames, n, out_fd);
  dprintf(out_fd, "END\n");
}

typedef struct { double t; int n; void *frames[48]; } origin_t;
// The stack that queued the block now running on this thread (CFRunLoopPerformBlock on main).
static _Thread_local origin_t *current_origin = NULL;

// HIToolbox's text, to tell its blocks apart without symbolizing.
static uintptr_t hit_lo = 0, hit_hi = 0;
static void find_hitoolbox(void) {
  for (uint32_t i = 0; i < _dyld_image_count(); i++) {
    const char *name = _dyld_get_image_name(i);
    if (!name || !strstr(name, "/HIToolbox.framework/")) continue;
    const struct mach_header_64 *h = (const struct mach_header_64 *)_dyld_get_image_header(i);
    intptr_t slide = _dyld_get_image_vmaddr_slide(i);
    const struct load_command *lc = (const struct load_command *)(h + 1);
    for (uint32_t c = 0; c < h->ncmds; c++, lc = (const struct load_command *)((const char *)lc + lc->cmdsize)) {
      if (lc->cmd != LC_SEGMENT_64) continue;
      const struct segment_command_64 *seg = (const struct segment_command_64 *)lc;
      if (strcmp(seg->segname, "__TEXT") == 0) { hit_lo = seg->vmaddr + slide; hit_hi = hit_lo + seg->vmsize; return; }
    }
  }
}

static void print_origin(const origin_t *o) {
  if (!o) { dprintf(out_fd, "(not inside a block queued with CFRunLoopPerformBlock)\n"); return; }
  dprintf(out_fd, "%.3f\n", o->t);
  backtrace_symbols_fd((void *const *)o->frames, o->n, out_fd);
}

static void my_CFRunLoopStop(CFRunLoopRef rl) {
  if (rl == CFRunLoopGetMain()) {
    char what[64]; snprintf(what, sizeof what, "STOP-MAIN#%ld", atomic_fetch_add(&stops, 1) + 1);
    stack(what);
    if (out_fd >= 0) { dprintf(out_fd, "QUEUED-BY\n"); print_origin(current_origin); dprintf(out_fd, "END-QUEUED\n"); }
  }
  CFRunLoopStop(rl);
}

static void my_CFRunLoopPerformBlock(CFRunLoopRef rl, CFTypeRef mode, void (^block)(void)) {
  if (rl != CFRunLoopGetMain() || out_fd < 0) { CFRunLoopPerformBlock(rl, mode, block); return; }
  origin_t *origin = malloc(sizeof *origin);
  origin->t = now(); origin->n = backtrace(origin->frames, 48);
  if (!hit_hi) find_hitoolbox();
  for (int i = 0; i < origin->n; i++) {
    uintptr_t a = (uintptr_t)origin->frames[i];
    if (a >= hit_lo && a < hit_hi) { dprintf(out_fd, "%.3f QUEUE-HITOOLBOX main=%d depth=%d\n", now(), pthread_main_np(), atomic_load(&main_depth)); break; }
  }
  void (^copied)(void) = Block_copy(block);
  CFRunLoopPerformBlock(rl, mode, ^{
    origin_t *saved = current_origin;
    current_origin = origin;
    copied();
    current_origin = saved;
    Block_release(copied);
    free(origin);
  });
}
INTERPOSE(my_CFRunLoopPerformBlock, CFRunLoopPerformBlock)
INTERPOSE(my_CFRunLoopStop, CFRunLoopStop)

static CFRunLoopRunResult my_CFRunLoopRunSpecific(CFRunLoopRef rl, CFStringRef mode, CFTimeInterval s, Boolean r)
    __asm__("_my_CFRunLoopRunSpecific");
extern CFRunLoopRunResult CFRunLoopRunSpecific(CFRunLoopRef rl, CFStringRef mode, CFTimeInterval s, Boolean r);
static CFRunLoopRunResult my_CFRunLoopRunSpecific(CFRunLoopRef rl, CFStringRef mode, CFTimeInterval s, Boolean r) {
  int m = pthread_main_np();
  if (m) atomic_fetch_add(&main_depth, 1);
  CFRunLoopRunResult res = CFRunLoopRunSpecific(rl, mode, s, r);
  if (m) atomic_fetch_sub(&main_depth, 1);
  return res;
}
INTERPOSE(my_CFRunLoopRunSpecific, CFRunLoopRunSpecific)

static CFRunLoopRunResult my_CFRunLoopRunInMode(CFStringRef mode, CFTimeInterval s, Boolean r) {
  int m = pthread_main_np();
  if (m) atomic_fetch_add(&main_depth, 1);
  CFRunLoopRunResult res = CFRunLoopRunInMode(mode, s, r);
  if (m) atomic_fetch_sub(&main_depth, 1);
  return res;
}
INTERPOSE(my_CFRunLoopRunInMode, CFRunLoopRunInMode)

// CFRunLoopRun, re-done here so the reason it returns is visible.
static void my_CFRunLoopRun(void) {
  int m = pthread_main_np();
  if (out_fd >= 0) dprintf(out_fd, "%.3f RUN-ENTER main=%d depth=%d\n", now(), m, atomic_load(&main_depth));
  CFRunLoopRunResult res;
  do {
    if (m) atomic_fetch_add(&main_depth, 1);
    res = CFRunLoopRunSpecific(CFRunLoopGetCurrent(), kCFRunLoopDefaultMode, 1.0e10, false);
    if (m) atomic_fetch_sub(&main_depth, 1);
  } while (res != kCFRunLoopRunStopped && res != kCFRunLoopRunFinished);
  if (out_fd >= 0) dprintf(out_fd, "%.3f RUN-RETURN main=%d result=%d (1 finished, 2 stopped) stops=%ld\n", now(), m, (int)res, atomic_load(&stops));
}
INTERPOSE(my_CFRunLoopRun, CFRunLoopRun)

static void my_exit(int code) {
  char what[64]; snprintf(what, sizeof what, "EXIT(%d)", code);
  stack(what);
  exit(code);
}
INTERPOSE(my_exit, exit)

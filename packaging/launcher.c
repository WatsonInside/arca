/*
 * Arca launcher: resolves its own bundle, points PYTHONHOME at the embedded
 * runtime and runs main.py **inside this very process** via libpython's
 * Py_BytesMain -- no execv.
 *
 * Why no execv: AppKit registers the Services port (Finder's "用 Arca 压缩 /
 * 解压" menu items) only for the process image the bundle declares.  execv-ing
 * into Resources/python/bin/python3.13 changes both the image path and the
 * code-signature identity, and AppKit then never opens the port ("Application
 * com.arca.archive never opened its Services port before the timeout"), so the
 * two services are registered in pbs but unreachable.  dlopen + Py_BytesMain
 * keeps the process as Contents/MacOS/Arca end to end.
 */
#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/stat.h>

static void drop_last_component(char *path) {
    char *slash = strrchr(path, '/');
    if (slash) *slash = '\0';
}

int main(int argc, char **argv) {
    char exe[PATH_MAX];
    char resolved[PATH_MAX];
    uint32_t size = sizeof(exe);
    if (_NSGetExecutablePath(exe, &size) != 0) {
        fprintf(stderr, "Arca: executable path too long\n");
        return 1;
    }
    if (!realpath(exe, resolved)) {
        strncpy(resolved, exe, sizeof(resolved) - 1);
        resolved[sizeof(resolved) - 1] = '\0';
    }

    /* .../Arca.app/Contents/MacOS/Arca -> .../Arca.app/Contents */
    drop_last_component(resolved);   /* MacOS  */
    drop_last_component(resolved);   /* Contents */

    char python_home[PATH_MAX];
    char libpython[PATH_MAX];
    char script[PATH_MAX];
    snprintf(python_home, sizeof(python_home), "%s/Resources/python", resolved);
    snprintf(libpython, sizeof(libpython), "%s/lib/libpython3.13.dylib", python_home);
    snprintf(script, sizeof(script), "%s/Resources/app/main.py", resolved);

    if (access(libpython, R_OK) != 0) {
        fprintf(stderr, "Arca: embedded libpython missing at %s\n", libpython);
        return 1;
    }

    setenv("PYTHONHOME", python_home, 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);
    setenv("PYTHONNOUSERSITE", "1", 1);
    /* keep the bundle self-contained even if the user has PYTHONPATH set */
    unsetenv("PYTHONPATH");
    unsetenv("PYTHONSTARTUP");

    void *py = dlopen(libpython, RTLD_LAZY | RTLD_GLOBAL);
    if (!py) {
        fprintf(stderr, "Arca: could not load %s: %s\n", libpython, dlerror());
        return 1;
    }
    int (*py_main)(int, char **) = (int (*)(int, char **))dlsym(py, "Py_BytesMain");
    if (!py_main) {
        fprintf(stderr, "Arca: Py_BytesMain missing: %s\n", dlerror());
        return 1;
    }

    /* Use the embedded binary as Python's prefix anchor, not the shell's
       python. Both modes ignore the system/user Python environment. */
    char interpreter[PATH_MAX];
    if (snprintf(interpreter, sizeof(interpreter), "%s/bin/python3.13", python_home) >= sizeof(interpreter)) return 1;
    if (argc > 1 && strcmp(argv[1], "--protected") == 0) {
        struct stat st;
        char station[PATH_MAX];
        umask(077);
        if (argc < 3 || getuid() == 0 || getuid() != geteuid() || !realpath(argv[2], station) ||
            strcmp(station, argv[2]) || lstat(station, &st) || !S_ISDIR(st.st_mode) ||
            st.st_uid != getuid() || (st.st_mode & 07777) != 0700) {
            fprintf(stderr, "Arca: protected workspace requires a private local directory (0700)\n");
            return 2;
        }
        const char *keys[] = {"HOME", "CFFIXED_USER_HOME", "ARCA_HOME", "ARCA_BUILD_DIR", "TMPDIR", NULL};
        for (int i=0; keys[i]; i++) if (setenv(keys[i], station, 1)) return 2;
        if (setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin", 1) || chdir(station)) return 2;
    }
    char **args = calloc((size_t)argc + 3, sizeof(char *));
    if (!args) return 1;
    args[0] = interpreter;
    args[1] = (char *)"-ISB";
    args[2] = script;
    for (int i = 1; i < argc; i++) args[i + 2] = argv[i];
    args[argc + 2] = NULL;

    return py_main(argc + 2, args);
}

#!/bin/sh
# herdr-job-queue: managed shim

tool=@TOOL@
real=@REAL@
jobq=@JOBQ@

# A bunx link next to bun now leads here, and bun picks bunx by its name.
case "$tool:${0##*/}" in bun:bunx) exec "$real" x "$@" ;; esac

is_heavy() {
    case "$tool" in
        blender)
            if [ "$#" -eq 1 ]; then
                case "$1" in --version|-v|--help|-h) return 1 ;; esac
            fi
            return 0 ;;
        cargo)
            case "${1-}" in +*) shift ;; esac ;;
    esac

    while [ "$#" -gt 0 ]; do
        case "$tool:$1" in
            cargo:--config|cargo:-Z|cargo:-C|cargo:--color|cargo:--manifest-path|\
            bun:--cwd|bun:--config|bun:-c|\
            npm:--prefix|npm:--workspace|npm:-w|npm:--userconfig|npm:--globalconfig|\
            npm:--cache|npm:--registry|npm:--loglevel|npm:--location)
                [ "$#" -gt 1 ] || return 1
                shift 2 ;;
            *:--) shift; break ;;
            *:-*) shift ;;
            *) break ;;
        esac
    done

    case "$tool:${1-}" in
        cargo:build|cargo:b|cargo:test|cargo:t|cargo:nextest|cargo:check|cargo:c|\
        cargo:clippy|cargo:run|cargo:r|cargo:bench|cargo:doc|cargo:miri|cargo:install|cargo:rustc|\
        zig:build|zig:build-exe|zig:build-lib|zig:build-obj|zig:test|zig:run|\
        bun:test|bun:build|bun:run|bun:install|bun:i|bun:add|bun:ci|\
        npm:run|npm:run-script|npm:test|npm:t|npm:ci|npm:install|npm:i|npm:add)
            return 0 ;;
        *) return 1 ;;
    esac
}

if [ -z "${JOBQ_BYPASS+x}" ] && is_heavy "$@" && [ -r "$jobq" ]; then
    exec /usr/bin/python3 "$jobq" run --auto "$tool" -- "$real" "$@"
fi
exec "$real" "$@"

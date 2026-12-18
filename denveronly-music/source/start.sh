set -eu
umask 077
if [ "$1" = worker ]; then
  chown 10001:10001 /music
  shift
else
  chown 10001:10001 /data
fi
exec gosu 10001:10001 "$@"

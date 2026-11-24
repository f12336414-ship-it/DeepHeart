"""Redis 8 queue. Each ready entry has its own absolute Redis field expiry."""

import os

from redis import Redis

from deepheart.scheduling.notifications import MAX_WAIT, identity


class NotificationQueue:
    def __init__(self, client, namespace):
        self.client = client
        prefix = "fastbot:notifications:{" + namespace + "}"
        self.keys = [prefix + ":ready", prefix + ":order"]
        self._put = client.register_script("""
            local t = redis.call('TIME')
            local micros = t[1]*1000000 + t[2]
            local now = math.floor(micros/1000)
            if tonumber(ARGV[2]) <= now then return 0 end
            redis.call('ZREMRANGEBYSCORE',KEYS[2],'-inf',micros-ARGV[3]*1000)
            redis.call('HSETEX',KEYS[1],'PXAT',ARGV[2],'FIELDS',1,ARGV[1],ARGV[1])
            redis.call('ZADD',KEYS[2],'NX',micros,ARGV[1])
            redis.call('PEXPIRE',KEYS[2],ARGV[3])
            return 1
        """)
        self._take = client.register_script("""
            for i=1,128 do
                local item=redis.call('ZPOPMIN',KEYS[2])
                if #item==0 then return false end
                local value=redis.call('HGETDEL',KEYS[1],'FIELDS',1,item[1])
                if value[1] then return value[1] end
            end
            return false
        """)

    @classmethod
    def configured(cls, state_dir, lane="notifications"):
        if lane not in ("notifications", "inbox", "replies"):
            raise ValueError("Unknown message queue")
        url = os.environ.get("DEEPHEART_NOTIFY_REDIS_URL", "redis://127.0.0.1:6379/0")
        password = os.environ.get("DEEPHEART_NOTIFY_REDIS_PASSWORD") or os.environ.get("REDIS_PASSWORD")
        client = Redis.from_url(url, password=password, socket_timeout=5, socket_connect_timeout=5)
        namespace = identity(str(state_dir.resolve()))[:24]
        return cls(client, namespace if lane == "notifications" else f"{namespace}-{lane}")

    def put(self, delivery, attempt, expires):
        return bool(self._put(keys=self.keys, args=[f"{delivery}:{attempt}", int(expires*1000), MAX_WAIT*1000]))

    def take(self):
        value = self._take(keys=self.keys)
        if not value:
            return None
        if isinstance(value, bytes):
            value = value.decode("ascii")
        delivery, attempt = value.rsplit(":", 1)
        return delivery, int(attempt)

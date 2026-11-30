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
            local expires = tonumber(ARGV[2])
            if expires <= now then return 0 end
            redis.call('ZREMRANGEBYSCORE',KEYS[2],'-inf',micros-ARGV[3]*1000)
            local added = redis.call('HSETEX',KEYS[1],'FNX','PXAT',expires,'FIELDS',1,ARGV[1],ARGV[1])
            if added == 0 then
                if redis.call('ZSCORE',KEYS[2],ARGV[1]) then return 1 end
                expires = redis.call('HPEXPIRETIME',KEYS[1],'FIELDS',1,ARGV[1])[1]
            end
            -- Append after the current tail even if the wall clock repeated or moved backward.
            local tail = redis.call('ZRANGE',KEYS[2],-1,-1,'WITHSCORES')
            if tail[2] then micros = math.max(micros,tonumber(tail[2])+1) end
            redis.call('ZADD',KEYS[2],string.format('%.0f',micros),ARGV[1])
            redis.call('PEXPIREAT',KEYS[2],expires,'NX')
            redis.call('PEXPIREAT',KEYS[2],expires,'GT')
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

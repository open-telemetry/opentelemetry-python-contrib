# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Valkey protocol vocabulary that is safe to report in telemetry.

Command arguments and server error messages can hold application data. These
tables separate the words defined by Valkey from the ones an application chose.
"""

from __future__ import annotations

# Container commands and their subcommands, as reported by ``COMMAND`` on Valkey
# 9.1, plus the ones only valkey-py or Sentinel know about. A subcommand missing
# here is still traced, but only its container command is reported.
SUBCOMMANDS: dict[str, frozenset[str]] = {
    "ACL": frozenset(
        (
            "CAT",
            "DELUSER",
            "DRYRUN",
            "GENPASS",
            "GETUSER",
            "HELP",
            "LIST",
            "LOAD",
            "LOG",
            "SAVE",
            "SETUSER",
            "USERS",
            "WHOAMI",
        )
    ),
    "CLIENT": frozenset(
        (
            "CACHING",
            "CAPA",
            "GETNAME",
            "GETREDIR",
            "HELP",
            "ID",
            "IMPORT-SOURCE",
            "INFO",
            "KILL",
            "LIST",
            "NO-EVICT",
            "NO-TOUCH",
            "PAUSE",
            "REPLY",
            "SETINFO",
            "SETNAME",
            "TRACKING",
            "TRACKINGINFO",
            "UNBLOCK",
            "UNPAUSE",
        )
    ),
    "CLUSTER": frozenset(
        (
            "ADDSLOTS",
            "ADDSLOTSRANGE",
            "BUMPEPOCH",
            "CANCELSLOTMIGRATIONS",
            "COUNT-FAILURE-REPORTS",
            "COUNTKEYSINSLOT",
            "DELSLOTS",
            "DELSLOTSRANGE",
            "FAILOVER",
            "FLUSHSLOT",
            "FLUSHSLOTS",
            "FORGET",
            "GETKEYSINSLOT",
            "GETSLOTMIGRATIONS",
            "HELP",
            "INFO",
            "KEYSLOT",
            "LINKS",
            "MEET",
            "MIGRATESLOTS",
            "MYID",
            "MYSHARDID",
            "NODES",
            "REPLICAS",
            "REPLICATE",
            "RESET",
            "SAVECONFIG",
            "SET-CONFIG-EPOCH",
            "SETSLOT",
            "SHARDS",
            "SLAVES",
            "SLOT-STATS",
            "SLOTS",
            "SYNCSLOTS",
        )
    ),
    "COMMAND": frozenset(("COUNT", "DOCS", "GETKEYS", "GETKEYSANDFLAGS", "HELP", "INFO", "LIST")),
    "COMMANDLOG": frozenset(("GET", "HELP", "LEN", "RESET")),
    "CONFIG": frozenset(("GET", "HELP", "RESETSTAT", "REWRITE", "SET")),
    "DEBUG": frozenset(("OBJECT",)),
    "FUNCTION": frozenset(("DELETE", "DUMP", "FLUSH", "HELP", "KILL", "LIST", "LOAD", "RESTORE", "STATS")),
    "LATENCY": frozenset(("DOCTOR", "GRAPH", "HELP", "HISTOGRAM", "HISTORY", "LATEST", "RESET")),
    "MEMORY": frozenset(("DOCTOR", "HELP", "MALLOC-STATS", "PURGE", "STATS", "USAGE")),
    "MODULE": frozenset(("HELP", "LIST", "LOAD", "LOADEX", "UNLOAD")),
    "OBJECT": frozenset(("ENCODING", "FREQ", "HELP", "IDLETIME", "REFCOUNT")),
    "PUBSUB": frozenset(("CHANNELS", "HELP", "NUMPAT", "NUMSUB", "SHARDCHANNELS", "SHARDNUMSUB")),
    "SCRIPT": frozenset(("DEBUG", "EXISTS", "FLUSH", "HELP", "KILL", "LOAD", "SHOW")),
    "SENTINEL": frozenset(
        (
            "CKQUORUM",
            "CONFIG",
            "FAILOVER",
            "FLUSHCONFIG",
            "GET-MASTER-ADDR-BY-NAME",
            "GET-PRIMARY-ADDR-BY-NAME",
            "HELP",
            "MASTER",
            "MASTERS",
            "MONITOR",
            "MYID",
            "PRIMARIES",
            "PRIMARY",
            "REMOVE",
            "REPLICAS",
            "RESET",
            "SENTINELS",
            "SET",
            "SLAVES",
        )
    ),
    "SLOWLOG": frozenset(("GET", "HELP", "LEN", "RESET")),
    "TFUNCTION": frozenset(("DELETE", "LIST", "LOAD")),
    "XGROUP": frozenset(("CREATE", "CREATECONSUMER", "DELCONSUMER", "DESTROY", "HELP", "SETID")),
    "XINFO": frozenset(("CONSUMERS", "GROUPS", "HELP", "STREAM")),
}

# Prefixes the server puts in front of its error replies. Scripts can reply with
# any text, so other leading words are not treated as an error code.
ERROR_CODES = frozenset(
    (
        "ASK",
        "BUSY",
        "BUSYGROUP",
        "BUSYKEY",
        "CLUSTERDOWN",
        "CROSSSLOT",
        "DENIED",
        "ERR",
        "EXECABORT",
        "INPROG",
        "INVALIDOBJ",
        "IOERR",
        "LOADING",
        "MASTERDOWN",
        "MISCONF",
        "MOVED",
        "NOAUTH",
        "NOGOODPRIMARY",
        "NOGOODSLAVE",
        "NOGROUP",
        "NOMASTERLINK",
        "NOPERM",
        "NOPROTO",
        "NOQUORUM",
        "NOREPLICAS",
        "NOSCRIPT",
        "NOTBUSY",
        "OOM",
        "READONLY",
        "REDIRECT",
        "TRYAGAIN",
        "UNBLOCKED",
        "UNKILLABLE",
        "WRONGPASS",
        "WRONGTYPE",
    )
)

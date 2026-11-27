"""Docker fixtures for the opt-in GDELT journal acceptance suite."""

import asyncio
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass

import httpx
import pytest
from neo4j import AsyncGraphDatabase
from neo4j.exceptions import ServiceUnavailable
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

NEO4J_PASSWORD = "odin-test-fixture"


def docker(*args: str) -> str:
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.STDOUT, timeout=300,
    ).strip()


@dataclass(frozen=True)
class Container:
    id: str
    port: int

    def command(self, *args: str) -> str:
        return docker(*args, self.id)

    @property
    def address(self) -> str:
        # Read the mapping again after a restart, when Docker may rebind it.
        return docker("port", self.id, f"{self.port}/tcp").splitlines()[0]

    @property
    def redis_url(self) -> str:
        return f"redis://{self.address}/0"

    async def restart_redis(self) -> str:
        self.command("kill")
        self.command("start")
        url = self.redis_url
        await wait_for_redis(url)
        return url


@contextmanager
def disposable_container(
    image: str, port: int, *, options: tuple[str, ...] = (), command: tuple[str, ...] = (),
):
    container_id = docker(
        "run", "--detach", "--label", "odin.test=gdelt-journal",
        "--publish", f"127.0.0.1::{port}", *options, image, *command,
    )
    container = Container(container_id, port)
    try:
        yield container
    finally:
        container.command("rm", "-f", "-v")


async def wait_for_redis(url: str) -> None:
    async with Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1) as redis:
        async with asyncio.timeout(30):
            while True:
                try:
                    await redis.ping()
                    return
                except (RedisConnectionError, RedisTimeoutError):
                    await asyncio.sleep(0.2)


@pytest.fixture
async def journal_container():
    with disposable_container(
        "redis:7-alpine", 6379,
        command=(
            "redis-server", "--appendonly", "yes", "--appendfsync", "always",
            "--maxmemory", "128mb", "--maxmemory-policy", "noeviction",
        ),
    ) as container:
        await wait_for_redis(container.redis_url)
        yield container


@pytest.fixture
async def cache_url():
    with disposable_container("redis:7-alpine", 6379) as container:
        url = container.redis_url
        await wait_for_redis(url)
        yield url


@pytest.fixture
async def neo4j_endpoint():
    with disposable_container(
        "neo4j:5-community", 7687,
        options=(
            "--env", f"NEO4J_AUTH=neo4j/{NEO4J_PASSWORD}",
            "--env", "NEO4J_server_memory_heap_max__size=512M",
            "--env", "NEO4J_server_memory_pagecache_size=128M",
        ),
    ) as container:
        url = f"bolt://{container.address}"
        async with AsyncGraphDatabase.driver(url, auth=("neo4j", NEO4J_PASSWORD)) as driver:
            async with asyncio.timeout(60):
                while True:
                    try:
                        await driver.verify_connectivity()
                        break
                    except ServiceUnavailable:
                        await asyncio.sleep(0.5)
        yield url, NEO4J_PASSWORD


@pytest.fixture
async def qdrant_url():
    with disposable_container("qdrant/qdrant:v1.13.2", 6333) as container:
        url = f"http://{container.address}"
        async with httpx.AsyncClient(timeout=1) as http:
            async with asyncio.timeout(30):
                while True:
                    try:
                        if (await http.get(f"{url}/readyz")).is_success:
                            break
                    except httpx.RequestError:
                        pass
                    await asyncio.sleep(0.2)
        yield url

import asyncio
import websockets
import requests
import json
from random import SystemRandom
import time

import logging
from config import TRACE

logger = logging.getLogger(__name__)
_delay_rng = SystemRandom()


class LoginError(Exception):
    pass


class SaveReplayError(Exception):
    pass


class PSWebsocketClient:
    websocket = None
    address = None
    login_uri = None
    username = None
    password = None
    last_message = None
    last_challenge_time = 0
    allow_spectators = False
    random_delay = False

    @classmethod
    async def create(cls, username, password, address):
        self = PSWebsocketClient()
        self.username = username
        self.password = password
        self.address = address
        self.websocket = await websockets.connect(self.address)
        self.login_uri = "https://play.pokemonshowdown.com/api/login"
        return self

    async def join_room(self, room_name):
        message = "/join {}".format(room_name)
        await self.send_message("", [message])
        logger.debug("Joined room '{}'".format(room_name))

    async def receive_message(self):
        message = await self.websocket.recv()
        logger.log(TRACE, "Received message from websocket: %s", message)
        return message

    async def wait_before_command(self):
        if self.random_delay:
            await asyncio.sleep(_delay_rng.uniform(0.5, 2.0))

    async def send_message(self, room, message_list):
        await self.wait_before_command()
        await self.send_now(room, message_list)

    async def send_now(self, room, message_list):
        """Send a command whose wait has already completed."""
        message = room + "|" + "|".join(message_list)
        if logger.isEnabledFor(TRACE):
            # Showdown's /trn command includes a signed login assertion.
            safe = "[login redacted]" if "|/trn " in message else message
            logger.log(TRACE, "Sending message to websocket: %s", safe)
        await self.websocket.send(message)
        self.last_message = message

    async def avatar(self, avatar):
        await self.send_message("", ["/avatar {}".format(avatar)])
        await self.send_message("", ["/cmd userdetails {}".format(self.username)])
        while True:
            # Wait for the query response and check the avatar
            # |queryresponse|QUERYTYPE|JSON
            msg = await self.receive_message()
            msg_split = msg.split("|")
            if msg_split[1] == "queryresponse":
                user_details = json.loads(msg_split[3])
                if user_details["avatar"] == avatar:
                    logger.info("Avatar set to {}".format(avatar))
                else:
                    logger.warning(
                        "Could not set avatar to {}, avatar is {}".format(
                            avatar, user_details["avatar"]
                        )
                    )
                break

    async def close(self):
        await self.websocket.close()

    async def get_id_and_challstr(self):
        while True:
            message = await self.receive_message()
            split_message = message.split("|")
            if split_message[1] == "challstr":
                return split_message[2], split_message[3]

    async def login(self):
        logger.info("Logging in...")
        client_id, challstr = await self.get_id_and_challstr()
        if self.password:
            response = requests.post(
                self.login_uri,
                data={
                    "name": self.username,
                    "pass": self.password,
                    "challstr": "|".join([client_id, challstr]),
                },
            )

        else:
            response = requests.post(
                self.login_uri,
                data={
                    "act": "getassertion",
                    "userid": self.username,
                    "challstr": "|".join([client_id, challstr]),
                },
            )

        if response.status_code == 200:
            if self.password:
                response_json = json.loads(response.text[1:])
                if "actionsuccess" not in response_json:
                    logger.error("Login Unsuccessful: {}".format(response_json))
                    raise LoginError("Could not log-in: {}".format(response_json))

                assertion = response_json.get("assertion")
            else:
                assertion = response.text

            message = ["/trn " + self.username + ",0," + assertion]
            logger.info("Successfully logged in")
            await self.send_message("", message)
            await asyncio.sleep(3)
        else:
            logger.error("Could not log-in\nDetails:\n{}".format(response.content))
            raise LoginError("Could not log-in")

    async def update_team(self, battle_format, team):
        if "random" in battle_format or "battlefactory" in battle_format:
            logger.info(
                "Setting team to None because the pokemon mode is {}".format(
                    battle_format
                )
            )
            message = ["/utm None"]
        else:
            message = ["/utm {}".format(team)]
        await self.send_message("", message)

    async def set_next_battle_visibility(self):
        command = "/hidenext off" if self.allow_spectators else "/hidenext"
        await self.send_message("", [command])

    async def challenge_user(self, user_to_challenge, battle_format, team):
        await self.set_next_battle_visibility()
        logger.info("Challenging {}...".format(user_to_challenge))
        await self.update_team(battle_format, team)
        message = ["/challenge {},{}".format(user_to_challenge, battle_format)]
        await self.send_message("", message)
        self.last_challenge_time = time.time()

    async def accept_challenge(self, battle_format, team, room_name):
        if room_name is not None:
            await self.join_room(room_name)

        await self.set_next_battle_visibility()
        logger.info("Waiting for a {} challenge".format(battle_format))
        await self.update_team(battle_format, team)
        username = None
        while username is None:
            msg = await self.receive_message()
            split_msg = msg.split("|")
            if (
                len(split_msg) == 9
                and split_msg[1] == "pm"
                and split_msg[3].strip().replace("!", "").replace("‽", "")
                == self.username
                and split_msg[4].startswith("/challenge")
                and split_msg[5] == battle_format
            ):
                username = split_msg[2].strip()

        message = ["/accept " + username]
        await self.send_message("", message)

    async def search_for_match(self, battle_format, team):
        await self.set_next_battle_visibility()
        logger.info("Searching for ranked {} match".format(battle_format))
        await self.update_team(battle_format, team)
        message = ["/search {}".format(battle_format)]
        await self.send_message("", message)

    async def leave_battle(self, battle_tag):
        message = ["/leave {}".format(battle_tag)]
        await self.send_message("", message)

        while True:
            msg = await self.receive_message()
            if battle_tag in msg and "deinit" in msg:
                return

    async def save_replay(self, battle_tag):
        message = ["/savereplay"]
        await self.send_message(battle_tag, message)

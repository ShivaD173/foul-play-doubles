import argparse
import logging
import math
import os
import sys
from dataclasses import dataclass, fields
from enum import Enum, auto
from logging.handlers import RotatingFileHandler
from typing import Optional

TRACE = 5
VERBOSE = 15
logging.addLevelName(TRACE, "TRACE")
logging.addLevelName(VERBOSE, "VERBOSE")
LOG_LEVELS = ("TRACE", "DEBUG", "VERBOSE", "INFO", "WARNING", "ERROR", "CRITICAL")


class CustomFormatter(logging.Formatter):
    def format(self, record):
        lvl = "{}".format(record.levelname)
        return "{} {}".format(lvl.ljust(8), record.getMessage())


class CustomRotatingFileHandler(RotatingFileHandler):
    def __init__(self, file_name, **kwargs):
        self.base_dir = "logs"
        if not os.path.exists(self.base_dir):
            os.mkdir(self.base_dir)

        super().__init__("{}/{}".format(self.base_dir, file_name), **kwargs)

    def do_rollover(self, new_file_name):
        new_file_name = new_file_name.replace("/", "_")
        self.baseFilename = "{}/{}".format(self.base_dir, new_file_name)
        self.doRollover()


def init_logging(level, log_to_file, file_level="DEBUG"):
    websockets_logger = logging.getLogger("websockets")
    websockets_logger.setLevel(logging.INFO)
    requests_logger = logging.getLogger("urllib3")
    requests_logger.setLevel(logging.INFO)

    # Gets the root logger to set handlers/formatters
    logger = logging.getLogger()
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(level)
    stdout_handler.setFormatter(CustomFormatter())
    logger.addHandler(stdout_handler)
    FoulPlayConfig.stdout_log_handler = stdout_handler

    if log_to_file:
        file_handler = CustomRotatingFileHandler("init.log")
        file_handler.setLevel(file_level)
        file_handler.setFormatter(CustomFormatter())
        logger.addHandler(file_handler)
        FoulPlayConfig.file_log_handler = file_handler

    # Skip building expensive search diagnostics unless a destination needs them.
    logger.setLevel(
        min(stdout_handler.level, file_handler.level)
        if log_to_file
        else stdout_handler.level
    )


class BotModes(Enum):
    attach = auto()
    challenge_user = auto()
    accept_challenge = auto()
    search_ladder = auto()


class SaveReplay(Enum):
    always = auto()
    never = auto()
    on_loss = auto()


@dataclass(frozen=True)
class NeuralSearchOptions:
    our_widening: float = 0.30
    opp_widening: float = 0.25
    max_actions: int = 16
    virtual_loss: float = 1.0
    cache_size: int = 16384
    root_our_widening: Optional[float] = None
    root_opp_widening: Optional[float] = None
    root_max_actions: Optional[int] = None
    min_actions: int = 1
    root_min_actions: Optional[int] = None
    root_opp_exploration: float = 0.0
    min_visits: int = 0
    visit_divisor: int = 32
    crit_delay: Optional[int] = None
    root_opp_mix: Optional[tuple[float, float, float]] = None
    root_opp_human_weight: float = 0.0
    human_checkpoint: Optional[str] = None

    @classmethod
    def from_args(cls, args):
        return cls(**{f.name: getattr(args, "neural_" + f.name) for f in fields(cls)})


def add_neural_options(parser, *, live):
    def unit_interval(value):
        value = float(value)
        if not 0 <= value <= 1:
            raise argparse.ArgumentTypeError("expected a number between 0 and 1")
        return value

    def opponent_mix(value):
        try:
            softmax, uniform, temperature = map(float, value.split(","))
        except ValueError:
            raise argparse.ArgumentTypeError(
                "expected SOFTMAX,UNIFORM,TEMPERATURE (e.g. 0.15,0.05,0.10)"
            ) from None
        if not (softmax >= 0 and uniform >= 0 and softmax + uniform <= 1):
            raise argparse.ArgumentTypeError(
                "softmax and uniform shares must be nonnegative and sum to at most 1"
            )
        if not (math.isfinite(temperature) and temperature > 0):
            raise argparse.ArgumentTypeError("expected a finite positive temperature")
        return softmax, uniform, temperature

    def virtual_loss(value):
        value = float(value)
        if not 0 <= value <= 255:
            raise argparse.ArgumentTypeError(
                "expected a virtual loss between 0 and 255"
            )
        return value

    def positive_count(value):
        if value.isdecimal() and int(value) > 0:
            return int(value)
        raise argparse.ArgumentTypeError("expected a positive count")

    def unsigned_count(value):
        if value.isdecimal() and int(value) < 2**32:
            return int(value)
        raise argparse.ArgumentTypeError("expected a nonnegative 32-bit integer")

    def visit_divisor(value):
        count = unsigned_count(value)
        if count == 0:
            raise argparse.ArgumentTypeError("expected a positive visit divisor")
        return count

    if live:
        sampling = parser.add_mutually_exclusive_group()
        sampling.add_argument(
            "--neural-samples",
            type=positive_count,
            default=4,
            help="Total opponent configurations per turn (default 4)",
        )
        sampling.add_argument(
            "--neural-samples-per-bring",
            type=positive_count,
            help="Override the total and draw this many spreads for every compatible reserve pair",
        )

    def batch_size(value):
        if value == "auto":
            return value
        if value.isdecimal() and 1 <= int(value) <= 512:
            return int(value)
        raise argparse.ArgumentTypeError("expected auto or 1 to 512")

    parser.add_argument(
        "--neural-checkpoint",
        required=not live,
        help="Path to openVGCengine ckpt_87000.pt for Champions post-preview MCTS",
    )
    parser.add_argument(
        "--neural-device",
        choices=("cpu", "mps", "auto"),
        default="cpu",
        help="Neural inference device (auto prefers available Apple MPS)",
    )
    parser.add_argument(
        "--neural-precision", choices=("fp32", "fp16", "bf16"), default="fp32"
    )
    parser.add_argument("--neural-threads", type=int, default=4)
    parser.add_argument(
        "--neural-our-widening",
        type=unit_interval,
        default=NeuralSearchOptions.our_widening,
        help="Our progressive widening exponent, 0 to 1 (default %(default)s)",
    )
    parser.add_argument(
        "--neural-opp-widening",
        type=unit_interval,
        default=NeuralSearchOptions.opp_widening,
        help="Opponent progressive widening exponent, 0 to 1 (default %(default)s)",
    )
    parser.add_argument(
        "--neural-min-actions",
        type=int,
        choices=range(1, 65),
        metavar="N",
        default=NeuralSearchOptions.min_actions,
        help="Minimum eligible pairs per side, subject to the cap and legal moves (default %(default)s)",
    )
    parser.add_argument(
        "--neural-root-min-actions",
        type=int,
        choices=range(1, 65),
        metavar="N",
        help="Root minimum per side (defaults to --neural-min-actions)",
    )
    parser.add_argument(
        "--neural-max-actions",
        type=int,
        choices=range(1, 65),
        metavar="N",
        default=NeuralSearchOptions.max_actions,
        help="Maximum eligible command pairs per side at any node, 1 to 64 (default %(default)s)",
    )
    parser.add_argument(
        "--neural-root-our-widening",
        type=unit_interval,
        help="Our root exponent, 0 to 1 (defaults to --neural-our-widening)",
    )
    parser.add_argument(
        "--neural-root-opp-widening",
        type=unit_interval,
        help="Opponent root exponent, 0 to 1 (defaults to --neural-opp-widening)",
    )
    parser.add_argument(
        "--neural-root-opp-human-weight",
        type=unit_interval,
        default=NeuralSearchOptions.root_opp_human_weight,
        help="Human policy weight in opponent root ranking, 0 to 1 (default 0, off)",
    )
    parser.add_argument(
        "--neural-human-checkpoint",
        help="Human reply policy (default reply_policy.pt beside --neural-checkpoint)",
    )
    opponent = parser.add_mutually_exclusive_group()
    opponent.add_argument(
        "--neural-root-opp-exploration",
        type=unit_interval,
        default=NeuralSearchOptions.root_opp_exploration,
        help="Fraction of root visits reserved evenly for eligible opponent replies, 0 to 1 (default %(default)s)",
    )
    opponent.add_argument(
        "--neural-root-opp-mix",
        nargs="?",
        const=(0.15, 0.05, 0.10),
        type=opponent_mix,
        metavar="SOFTMAX,UNIFORM,TEMPERATURE",
        help="Sample root replies after minimum visits (flag alone uses 0.15,0.05,0.10, remaining 80%% UCB)",
    )
    parser.add_argument(
        "--neural-root-max-actions",
        type=int,
        choices=range(1, 65),
        metavar="N",
        help="Root command pairs per side, 1 to 64 (defaults to --neural-max-actions)",
    )
    parser.add_argument(
        "--neural-min-visits",
        type=unsigned_count,
        default=NeuralSearchOptions.min_visits,
        help="Maximum adaptive visit floor per eligible action on each side (0 disables it)",
    )
    parser.add_argument(
        "--neural-visit-divisor",
        type=visit_divisor,
        default=NeuralSearchOptions.visit_divisor,
        help="Divide visits per eligible action by this value to set the floor (default %(default)s)",
    )
    parser.add_argument(
        "--neural-crit-delay",
        type=unsigned_count,
        help="Skip ordinary crits for the first N selections of each matchup (0 for immediate, omit to disable)",
    )
    loss = parser.add_mutually_exclusive_group()
    if not live:
        loss.add_argument(
            "--vl-sweep",
            nargs="+",
            type=virtual_loss,
            metavar="WEIGHT",
            help="Benchmark these virtual losses with leaf and root diagnostics",
        )
    loss.add_argument(
        "--neural-virtual-loss",
        type=virtual_loss,
        metavar="WEIGHT",
        default=NeuralSearchOptions.virtual_loss,
        help="Temporary zero-score visit weight per in-flight move, 0 to 255 including fractions (default %(default)s)",
    )
    parser.add_argument(
        "--neural-cache-size",
        type=positive_count,
        default=NeuralSearchOptions.cache_size,
        help="Maximum cached observations per decision (default %(default)s)",
    )
    parser.add_argument(
        "--neural-batch-size",
        type=batch_size,
        metavar="N|auto",
        help="In-flight searches (1 to 512) or auto-tune at startup. Defaults to auto on MPS and 32 on CPU.",
    )


class _FoulPlayConfig:
    battle_bot_module: str
    websocket_uri: str
    username: str
    password: str
    avatar: str
    bot_mode: BotModes
    allow_ladder_bots: Optional[bool] = None
    allow_spectators: bool = False
    random_delay: bool = False
    coach: bool = False
    battle_room: Optional[str] = None
    pokemon_format: str = ""
    smogon_stats: str = None
    neural_checkpoint: Optional[str] = None
    neural_device: str = "cpu"
    neural_batch_size: int | str | None = None
    neural_precision: str = "fp32"
    neural_threads: int = 4
    neural_search_options = NeuralSearchOptions()
    neural_samples: int = 4
    neural_samples_per_bring: Optional[int] = None
    search_time_ms: int
    parallelism: int
    run_count: int
    team_name: str
    team_list: str = None
    user_to_challenge: str
    save_replay: SaveReplay
    room_name: str
    damage_calc_type: str
    log_level: str
    log_to_file: bool
    file_log_level: str = "DEBUG"
    stdout_log_handler: logging.StreamHandler
    file_log_handler: Optional[CustomRotatingFileHandler]

    def configure(self):
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--websocket-uri",
            help="The PokemonShowdown websocket URI, e.g. wss://sim3.psim.us/showdown/websocket",
        )
        parser.add_argument("--ps-username", required=True)
        parser.add_argument(
            "--ps-password", help="Prompted securely if omitted with --attach"
        )
        parser.add_argument("--ps-avatar", default=None)
        parser.add_argument("--bot-mode", choices=[e.name for e in BotModes])
        ladder_bots = parser.add_mutually_exclusive_group()
        ladder_bots.add_argument(
            "--block-bots",
            dest="allow_ladder_bots",
            action="store_false",
            help="Ask Showdown to avoid bot opponents on the ladder (/blockbots).",
        )
        ladder_bots.add_argument(
            "--allow-bots",
            dest="allow_ladder_bots",
            action="store_true",
            help="Opt in to bot opponents on the ladder (/allowbots).",
        )
        parser.set_defaults(allow_ladder_bots=None)
        parser.add_argument(
            "--allow-spectators",
            action="store_true",
            help="Request public listing for new ladder battles and challenges (hidden by default).",
        )
        parser.add_argument(
            "--random-delay",
            action="store_true",
            help="Wait a random 0.5–2 seconds before each Showdown command, in addition to search time.",
        )
        parser.add_argument(
            "--attach",
            action="store_true",
            help="Coach a Champions battle already running on this account. Skip matchmaking.",
        )
        parser.add_argument(
            "--battle-room",
            help="Attach to this battle ID when several games are active.",
        )
        parser.add_argument(
            "--coach",
            "--advice",
            action="store_true",
            help="Print team and turn recommendations with selection probabilities. "
            "You submit choices manually in Showdown.",
        )
        parser.add_argument(
            "--user-to-challenge",
            default=None,
            help="If bot_mode is `challenge_user`, this is required",
        )
        parser.add_argument(
            "--pokemon-format", default="", help="e.g. gen9randombattle"
        )
        parser.add_argument(
            "--smogon-stats-format",
            default=None,
            help="Overwrite which smogon stats are used to infer unknowns. If not set, defaults to the --pokemon-format value.",
        )
        parser.add_argument(
            "--search-time-ms",
            type=int,
            default=100,
            help="Milliseconds for the whole team preview, a neural turn, or each standard turn sample",
        )
        parser.add_argument(
            "--search-parallelism",
            type=int,
            default=1,
            help="Number of states to search in parallel",
        )
        parser.add_argument(
            "--run-count",
            type=int,
            default=1,
            help="Number of PokemonShowdown battles to run",
        )
        parser.add_argument(
            "--team-name",
            default=None,
            help="Which team to use. Can be a filename or a foldername relative to ./teams/teams/. "
            "If a foldername, a random team from that folder will be chosen each battle. "
            "If not set, defaults to the --pokemon-format value.",
        )
        parser.add_argument(
            "--save-replay",
            default="never",
            choices=[e.name for e in SaveReplay],
            help="When to save replays",
        )
        parser.add_argument(
            "--team-list",
            default=None,
            help="A path to a text file containing a list of team names to choose from in order. Takes precedence over --team-name.",
        )
        parser.add_argument(
            "--room-name",
            default=None,
            help="If bot_mode is `accept_challenge`, the room to join while waiting",
        )
        parser.add_argument(
            "--log-level",
            type=str.upper,
            choices=LOG_LEVELS,
            help="Console level (default DEBUG, WARNING in coach mode)",
        )
        parser.add_argument(
            "--log-to-file",
            action="store_true",
            help="Write logs to the logs/ directory",
        )
        parser.add_argument(
            "--file-log-level",
            type=str.upper,
            choices=LOG_LEVELS,
            default="DEBUG",
            help="File level when --log-to-file is enabled (default DEBUG)",
        )

        add_neural_options(parser, live=True)
        args = parser.parse_args()
        if args.attach or args.battle_room or args.bot_mode == "attach":
            args.bot_mode = "attach"
            args.coach = True
            args.websocket_uri = (
                args.websocket_uri or "wss://sim3.psim.us/showdown/websocket"
            )
        elif not (args.bot_mode and args.pokemon_format and args.websocket_uri):
            parser.error(
                "Supply --bot-mode, --pokemon-format and --websocket-uri or use --attach"
            )
        elif args.ps_password is None:
            parser.error("Supply --ps-password when starting a battle")
        if args.neural_checkpoint or args.bot_mode == "attach":
            if args.pokemon_format and args.pokemon_format.removesuffix("bo3") not in {
                "gen9championsvgc2026regmc",
                "gen9championsvgc2026regmd",
            }:
                parser.error(
                    "neural search and attachment support Champions Reg M-C and M-D"
                )
        if args.neural_checkpoint:
            if args.neural_threads < 1 or args.search_time_ms < 1:
                parser.error("neural threads and search time must be positive")
        elif args.neural_root_opp_human_weight:
            parser.error("--neural-root-opp-human-weight requires --neural-checkpoint")
        self.neural_checkpoint = args.neural_checkpoint
        self.neural_device = args.neural_device
        self.neural_batch_size = args.neural_batch_size
        self.neural_precision = args.neural_precision
        self.neural_threads = args.neural_threads
        self.neural_search_options = NeuralSearchOptions.from_args(args)
        self.neural_samples = args.neural_samples
        self.neural_samples_per_bring = args.neural_samples_per_bring
        self.websocket_uri = args.websocket_uri
        self.username = args.ps_username
        self.password = args.ps_password
        self.avatar = args.ps_avatar
        self.bot_mode = BotModes[args.bot_mode]
        self.allow_ladder_bots = args.allow_ladder_bots
        self.allow_spectators = args.allow_spectators
        self.random_delay = args.random_delay
        self.coach = args.coach
        self.battle_room = args.battle_room
        self.pokemon_format = args.pokemon_format
        self.smogon_stats = args.smogon_stats_format
        self.search_time_ms = args.search_time_ms
        self.parallelism = args.search_parallelism
        self.run_count = args.run_count
        self.team_name = args.team_name or self.pokemon_format
        self.team_list = args.team_list
        self.user_to_challenge = args.user_to_challenge
        self.save_replay = SaveReplay[args.save_replay]
        self.room_name = args.room_name
        self.log_level = args.log_level or ("WARNING" if self.coach else "DEBUG")
        self.log_to_file = args.log_to_file
        self.file_log_level = args.file_log_level

    def validate_config(self):
        if self.bot_mode == BotModes.challenge_user:
            assert (
                self.user_to_challenge is not None
            ), "If bot_mode is `CHALLENGE_USER, you must declare USER_TO_CHALLENGE"


FoulPlayConfig = _FoulPlayConfig()

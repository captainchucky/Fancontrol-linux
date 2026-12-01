"""Shuffle collected test functions reproducibly using pytest's public hook."""
import os
import random


def pytest_collection_modifyitems(items):
    random.Random(int(os.environ["FANCONTROL_TEST_SEED"])).shuffle(items)

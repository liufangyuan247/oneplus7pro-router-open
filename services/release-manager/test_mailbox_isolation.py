import errno
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('mailbox_validation', Path(__file__).with_name('validate-mailbox-state.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def evaluate(program, number, domain=0, arch=0xc00000b7):
    data = {0: number, 4: arch, 16: domain}
    accumulator, cursor = 0, 0
    for _ in range(200):
        code, yes, no, value = program[cursor]
        if code == 0x20:
            accumulator = data[value]
        elif code == 0x15:
            cursor += yes if accumulator == value else no
        elif code == 0x06:
            return value
        else:
            raise AssertionError('Unknown BPF instruction')
        cursor += 1
    raise AssertionError('Filter did not terminate')


class MailboxNetworkIsolationTests(unittest.TestCase):
    def test_only_unix_sockets_and_inherited_listener_operations_are_allowed(self):
        program = m.network_filter()
        allowed = 0x7fff0000
        denied = 0x50000 | errno.EPERM
        for domain in [2, 10, 16, 17, 40]:
            self.assertEqual(evaluate(program, 198, domain), denied)
            self.assertEqual(evaluate(program, 199, domain), denied)
        self.assertEqual(evaluate(program, 198, 1), allowed)
        for number in [200, 203, 206, 211, 269, 97, 268, 425, 426, 427]:
            self.assertEqual(evaluate(program, number), denied)
        for number in [63, 64, 66, 201, 202, 242, 220]:
            self.assertEqual(evaluate(program, number), allowed)
        self.assertEqual(evaluate(program, 64, arch=0), denied)


if __name__ == '__main__': unittest.main()

# 2026-11-28: konwencja obsług kroków systemowych - `handler="a.b"` w BPMN
# to funkcja wf.handlers.a.b (`-` -> `_`), a każda obsługa użyta w modelach
# z tests/fixtures/models jest zarejestrowana.
import unittest
from pathlib import Path

from wf import handlers
from wf.engine import read_service_calls

FIXTURES = Path(__file__).parent / 'fixtures' / 'models'


class HandlerConventionTest(unittest.TestCase):

  def test_every_handler_lives_in_module_named_by_prefix(self):
    names = handlers.registered()
    self.assertTrue(names)
    for name in names:
      prefix, _, action = name.partition('.')
      fn = handlers.get_handler(name)
      self.assertEqual(f'{fn.__module__}.{fn.__name__}',
                       f"wf.handlers.{prefix}.{action.replace('-', '_')}", name)

  def test_decorator_rejects_handler_in_wrong_module(self):
    def relacje(ctx):
      return handlers.done()
    relacje.__module__ = 'wf.handlers.obiegi'
    with self.assertRaises(ValueError):
      handlers.handler('akty.relacje')(relacje)

  def test_decorator_rejects_function_named_differently(self):
    def other(ctx):
      return handlers.done()
    other.__module__ = 'wf.handlers.akty'
    with self.assertRaises(ValueError):
      handlers.handler('akty.nowy')(other)

  def test_fixture_models_use_registered_handlers(self):
    used = set()
    for path in FIXTURES.rglob('*.bpmn'):
      for calls in read_service_calls(path.read_text(encoding='utf-8')).values():
        used.update(call.handler for call in calls.values() if call.handler)
    self.assertTrue(used)
    self.assertEqual(sorted(used - set(handlers.registered())), [])


if __name__ == '__main__':
  unittest.main()

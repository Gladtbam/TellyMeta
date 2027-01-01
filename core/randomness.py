"""全程序共用的随机源。

使用操作系统的安全随机数，不能从以往的结果推算之后的签到、掉落与开奖。
函数与标准库 ``random`` 中的同名函数用法相同，标准库的不得直接使用。
"""

from random import SystemRandom

_system = SystemRandom()

random = _system.random
randint = _system.randint
choice = _system.choice
choices = _system.choices
sample = _system.sample
shuffle = _system.shuffle

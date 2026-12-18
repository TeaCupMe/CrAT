# Аппаратные профили

[BluePill Basic v1](bluepill_basic.yaml) соответствует [проектной карте стенда](../../docs/base-bench.md#профиль-bluepill-basic-v1). Из корня выполните [статическую проверку](../../docs/hardware-profile.md#статическая-проверка-c3) с требованиями первой лабораторной.

```sh
uv run --locked crat-check-hardware examples/profiles/bluepill_basic.yaml examples/requirements/uart_gpio_control.yaml
```

Сведения об экземпляре стенда и результаты физических испытаний в профиль не входят.

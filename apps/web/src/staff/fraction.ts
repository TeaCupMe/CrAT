// The server uses fractions of decimal literals. Keep comparisons and contributions
// exact, even when distinct values would round to the same displayed hundredth.
export class Fraction {
  private readonly n: bigint;
  private readonly d: bigint;

  private constructor(n: bigint, d = 1n) {
    if (d === 0n) throw Error("Нулевой знаменатель");
    let a = n < 0 ? -n : n;
    let b = d < 0 ? -d : d;
    while (b) [a, b] = [b, a % b];
    const factor = d < 0 ? -a : a;
    this.n = n / factor;
    this.d = d / factor;
  }

  static decimal(value: number | string) {
    const match = /^(-?)(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/i.exec(String(value));
    if (!match) throw Error("Требуется десятичное число");
    const digits = BigInt(match[1]! + match[2]! + (match[3] ?? ""));
    const places = (match[3]?.length ?? 0) - Number(match[4] ?? 0);
    if (Math.abs(places) > 350) throw Error("Число вне диапазона");
    return places < 0 ? new Fraction(digits * 10n ** BigInt(-places))
      : new Fraction(digits, 10n ** BigInt(places));
  }

  add(b: Fraction) { return new Fraction(this.n * b.d + b.n * this.d, this.d * b.d); }
  sub(b: Fraction) { return new Fraction(this.n * b.d - b.n * this.d, this.d * b.d); }
  mul(b: Fraction) { return new Fraction(this.n * b.n, this.d * b.d); }
  div(b: Fraction) { return new Fraction(this.n * b.d, this.d * b.n); }
  compare(b: Fraction) {
    const delta = this.n * b.d - b.n * this.d;
    return delta < 0n ? -1 : delta > 0n ? 1 : 0;
  }

  // Display conversions only. Grading rounds half up exactly once.
  number() { return Number(this.n * 10n ** 16n / this.d) / 1e16; }
  hundredths() {
    if (this.n < 0n) throw Error("Оценка не может быть отрицательной");
    const value = (200n * this.n + this.d) / (2n * this.d);
    return String(value / 100n) + "." + String(value % 100n).padStart(2, "0");
  }
}

export const decimal = Fraction.decimal;
export const zero = decimal(0);
export const one = decimal(1);

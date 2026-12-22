<?php

namespace App\Support;

use Carbon\CarbonImmutable;
use IntlCalendar;

/**
 * The new year the panels celebrate today, if any. The dates come from the calendars themselves, so no year has to be
 * entered: the Gregorian calendar, the Chinese calendar, and the Persian calendar. ICU can place the Chinese new year a
 * day off when the new moon falls close to midnight in Beijing, which only moves the edges of a season by that day.
 */
enum Season: string
{
    case NewYear = 'new-year';
    case LunarNewYear = 'lunar-new-year';
    case Nowruz = 'nowruz';

    /** The season to show, in the display timezone of the control plane. */
    public static function current(): ?self
    {
        return match (config('seasons.mode')) {
            'auto' => self::on(self::today()),
            'preview' => self::tryFrom((string) request()->query('season')),
            default => null,
        };
    }

    /** Now, in the display timezone of the control plane. */
    public static function today(): CarbonImmutable
    {
        return CarbonImmutable::now((string) app(PlatformSettings::class)->valueOrDefault('display', 'timezone'));
    }

    public static function on(CarbonImmutable $day): ?self
    {
        foreach (self::cases() as $season) {
            if ($season->includes($day)) {
                return $season;
            }
        }

        return null;
    }

    public function greeting(CarbonImmutable $day): string
    {
        return match ($this) {
            self::NewYear => $day->month === 12 ? 'Happy holidays' : 'Happy New Year',
            self::LunarNewYear => 'Happy Lunar New Year',
            self::Nowruz => 'Happy Nowruz',
        };
    }

    /**
     * The greeting as it is written where the day is celebrated.
     *
     * @return array{text: string, lang: string, dir: string}|null
     */
    public function nativeGreeting(): ?array
    {
        return match ($this) {
            self::NewYear => null,
            self::LunarNewYear => ['text' => '新年快乐', 'lang' => 'zh-Hans', 'dir' => 'ltr'],
            self::Nowruz => ['text' => 'نوروز مبارک', 'lang' => 'fa', 'dir' => 'rtl'],
        };
    }

    /** The drawing of the season, shared with Fleet web, the documentation and the website. */
    public function scene(): string
    {
        return (string) file_get_contents(resource_path("season/{$this->value}.svg"));
    }

    public function icon(): string
    {
        return match ($this) {
            self::NewYear => 'phosphor-snowflake',
            self::LunarNewYear => 'phosphor-lamp-pendant',
            self::Nowruz => 'phosphor-flower-tulip',
        };
    }

    private function includes(CarbonImmutable $day): bool
    {
        // Days before the first day of the year, and days after it. The lunar season ends with the lantern festival on the
        // fifteenth day, and Nowruz with the thirteenth day.
        [$before, $after] = match ($this) {
            self::NewYear => [12, 2],
            self::LunarNewYear => [5, 14],
            self::Nowruz => [5, 12],
        };
        // Noon UTC of the date, so the calendar and the date always name the same day.
        $noon = CarbonImmutable::create($day->year, $day->month, $day->day, 12, 0, 0, 'UTC');
        $calendar = IntlCalendar::createInstance('UTC', match ($this) {
            self::NewYear => 'en_US@calendar=gregorian',
            self::LunarNewYear => 'en_US@calendar=chinese',
            self::Nowruz => 'en_US@calendar=persian',
        });
        for ($offset = -$after; $offset <= $before; $offset++) {
            $calendar->setTime($noon->addDays($offset)->getTimestamp() * 1000);
            if ($calendar->get(IntlCalendar::FIELD_MONTH) === 0 && $calendar->get(IntlCalendar::FIELD_DAY_OF_MONTH) === 1
                && $calendar->get(IntlCalendar::FIELD_IS_LEAP_MONTH) === 0) {
                return true;
            }
        }

        return false;
    }
}

<?php

namespace Tests\Feature;

use App\Models\User;
use App\Support\PlatformSettings;
use App\Support\Season;
use Carbon\CarbonImmutable;
use Illuminate\Foundation\Testing\RefreshDatabase;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class SeasonTest extends TestCase
{
    use RefreshDatabase;

    /** @return iterable<string, array{string, ?Season}> */
    public static function days(): iterable
    {
        yield 'before the holidays' => ['2026-12-19', null];
        yield 'the holidays start' => ['2026-12-20', Season::NewYear];
        yield 'new year' => ['2027-01-01', Season::NewYear];
        yield 'the holidays end' => ['2027-01-03', Season::NewYear];
        yield 'after the holidays' => ['2027-01-04', null];
        yield 'lunar new year 2028' => ['2028-01-26', Season::LunarNewYear];
        yield 'five days before it' => ['2028-01-21', Season::LunarNewYear];
        yield 'six days before it' => ['2028-01-20', null];
        yield 'the lantern festival' => ['2028-02-09', Season::LunarNewYear];
        yield 'the day after it' => ['2028-02-10', null];
        yield 'lunar new year 2027, near midnight in Beijing' => ['2027-02-06', Season::LunarNewYear];
        yield 'lunar new year 2034' => ['2034-02-19', Season::LunarNewYear];
        yield 'nowruz 2027' => ['2027-03-21', Season::Nowruz];
        yield 'nowruz 2028' => ['2028-03-20', Season::Nowruz];
        yield 'five days before it, 2028' => ['2028-03-15', Season::Nowruz];
        yield 'six days before it, 2028' => ['2028-03-14', null];
        yield 'the thirteenth day' => ['2028-04-01', Season::Nowruz];
        yield 'the day after the thirteenth' => ['2028-04-02', null];
        yield 'summer' => ['2027-07-01', null];
    }

    #[DataProvider('days')]
    public function test_the_calendars_decide_the_season(string $day, ?Season $season): void
    {
        $this->assertSame($season, Season::on(CarbonImmutable::parse($day.' 23:30', 'UTC')));
    }

    public function test_every_year_has_all_three_and_they_never_overlap(): void
    {
        for ($year = 2027; $year <= 2047; $year++) {
            $runs = [];
            for ($day = CarbonImmutable::create($year, 1, 10); $day->lt(CarbonImmutable::create($year + 1, 1, 10)); $day = $day->addDay()) {
                $season = Season::on($day);
                if ($season !== null && end($runs) !== $season) {
                    $runs[] = $season;
                }
            }
            $this->assertSame([Season::LunarNewYear, Season::Nowruz, Season::NewYear], $runs, "year {$year}");
        }
    }

    public function test_the_published_dates_of_the_next_twenty_years_are_in_season(): void
    {
        $lunar = ['2027-02-06', '2028-01-26', '2029-02-13', '2030-02-03', '2031-01-23', '2032-02-11', '2033-01-31', '2034-02-19', '2035-02-08', '2036-01-28', '2037-02-15',
            '2038-02-04', '2039-01-24', '2040-02-12', '2041-02-01', '2042-01-22', '2043-02-10', '2044-01-30', '2045-02-17', '2046-02-06', '2047-01-26'];
        foreach ($lunar as $day) {
            $this->assertSame(Season::LunarNewYear, Season::on(CarbonImmutable::parse($day)), $day);
        }
        for ($year = 2027; $year <= 2047; $year++) {
            $this->assertSame(Season::NewYear, Season::on(CarbonImmutable::create($year, 1, 1)), "new year {$year}");
            // Nowruz falls on 20 or 21 March in all of these years.
            $this->assertSame(Season::Nowruz, Season::on(CarbonImmutable::create($year, 3, 20)), "nowruz {$year}");
            $this->assertSame(Season::Nowruz, Season::on(CarbonImmutable::create($year, 3, 21)), "nowruz {$year}");
        }
    }

    public function test_the_display_timezone_of_the_control_plane_decides_the_day(): void
    {
        config(['seasons.mode' => 'auto']);
        $this->travelTo(CarbonImmutable::parse('2026-12-19 18:00', 'UTC'));
        $this->assertNull(Season::current());

        app(PlatformSettings::class)->update('display', ['timezone' => 'Asia/Singapore']);
        $this->assertSame(Season::NewYear, Season::current());
    }

    public function test_the_panels_are_decorated_only_in_season(): void
    {
        config(['seasons.mode' => 'auto']);
        $admin = User::factory()->admin()->create();

        $this->travelTo(CarbonImmutable::parse('2027-03-21 12:00', 'UTC'));
        $this->get('/admin/login')->assertOk()->assertSee('Happy Nowruz')->assertSee('lang="fa"', false);
        $this->actingAs($admin)->get('/admin')->assertOk()->assertSee('data-season="nowruz"', false)->assertSee('data-testid="season-toggle"', false);

        $this->travelTo(CarbonImmutable::parse('2027-07-01 12:00', 'UTC'));
        $this->get('/admin')->assertOk()->assertDontSee('data-season=', false)->assertDontSee('season-toggle', false);
    }

    public function test_a_request_names_a_season_only_in_preview(): void
    {
        $this->travelTo(CarbonImmutable::parse('2027-07-01 12:00', 'UTC'));
        config(['seasons.mode' => 'auto']);
        $this->get('/admin/login?season=nowruz')->assertDontSee('data-season=', false);
        config(['seasons.mode' => 'preview']);
        $this->get('/admin/login?season=nowruz')->assertSee('data-season="nowruz"', false);
        $this->get('/admin/login?season=unknown')->assertOk()->assertDontSee('data-season=', false);
        config(['seasons.mode' => 'off']);
        $this->travelTo(CarbonImmutable::parse('2027-01-01 12:00', 'UTC'));
        $this->get('/admin/login')->assertDontSee('data-season=', false);
    }
}

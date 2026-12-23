<?php

namespace App\Http\Controllers\Admin;

use App\Http\Controllers\Controller;
use App\Models\EarlierValue;
use App\Support\EarlierValues;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;

class EarlierValueController extends Controller
{
    public function index(string $subject, string $id): JsonResponse
    {
        abort_unless(in_array($subject, EarlierValue::SUBJECTS, true), 404);

        return response()->json(['data' => EarlierValue::query()->where('subject', $subject)->where('subject_id', $id)->latest('id')->cursorPaginate(20)]);
    }

    public function restore(Request $request, EarlierValue $earlierValue): JsonResponse
    {
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        $operation = EarlierValues::restore($earlierValue, $request->user(), $request->ip(), $confirmation);

        return response()->json(['data' => ['restored' => true, 'operation_id' => $operation?->getKey()]], $operation === null ? 200 : 202);
    }
}
